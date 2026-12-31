"""The shares of records outside a full sync's date window, settled before the licence access limit lifts."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.connectors.core.sync import shares_outside_window as mod
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage, FullSyncSeen
from app.connectors.core.sync.shares_outside_window import settle_shares_outside_window

_LOG = logging.getLogger("test")
WINDOW = FullSyncCoverage(window_start_ms=1_700_000_000_000)
INHERIT, BELONGS, HIERARCHY = "inheritPermissions", "belongsTo", "nodeRelations"


class Graph:
    """Edges as (from, to, collection); nodes as key -> fields."""

    def __init__(self, edges: set[tuple[str, str, str]], nodes: dict[str, dict[str, Any]]) -> None:
        self.edges = edges
        self.nodes = nodes
        self.fail_delete = False

    async def edge_neighbors(self, collection: str, keys: list[str], *, match: Any, transaction: Any = None) -> dict:  # noqa: ANN401
        out: dict[str, list[str]] = {}
        for frm, to, coll in self.edges:
            key = frm.partition("/")[2]
            if coll == match.collection and frm.startswith(f"{collection}/") and key in keys and to.startswith("recordGroups/"):
                out.setdefault(key, []).append(to)
        return out

    async def get_nodes_by_field_in(self, collection: str, field: str, keys: list[str], *, return_fields: list[str],
                                    transaction: Any = None, raise_on_error: bool = False) -> list[dict]:  # noqa: ANN401
        return [{"_key": k, **self.nodes[k]} for k in keys if k in self.nodes]

    async def delete_edge(self, from_id: str, from_collection: str, to_id: str, to_collection: str, collection: str,
                          transaction: Any = None) -> bool:  # noqa: ANN401
        if self.fail_delete:
            raise ConnectionError("graph down")
        edge = (f"{from_collection}/{from_id}", f"{to_collection}/{to_id}", collection)
        removed = edge in self.edges
        self.edges.discard(edge)
        return removed


def _shared_file(edges: set, key: str, home: str, *shared: str) -> None:
    edges.add((f"records/{key}", f"recordGroups/{home}", INHERIT))
    edges.add((f"records/{key}", f"recordGroups/{home}", BELONGS))
    for group in shared:
        edges |= {(f"records/{key}", f"recordGroups/{group}", INHERIT), (f"records/{key}", f"recordGroups/{group}", BELONGS),
                  (f"recordGroups/{group}", f"records/{key}", HIERARCHY)}


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> Graph:
    edges: set[tuple[str, str, str]] = set()
    _shared_file(edges, "f1", "general", "sales", "finance")   # old file shared into two more channels
    _shared_file(edges, "f2", "general")                       # old file in its channel only
    _shared_file(edges, "f3", "general", "sales")              # new file: read by this sync
    nodes = {
        "f1": {"recordGroupId": "general", "externalRecordId": "F1"},
        "f2": {"recordGroupId": "general", "externalRecordId": "F2"},
        "f3": {"recordGroupId": "general", "externalRecordId": "F3"},
        "general": {"externalGroupId": "C-GEN"}, "sales": {"externalGroupId": "C-SALES"},
        "finance": {"externalGroupId": "C-FIN"},
    }
    g = Graph(edges, nodes)
    monkeypatch.setattr(mod, "plan_missed", AsyncMock(return_value=([], ["records/f1", "records/f2", "recordGroups/t9"], 0)))
    monkeypatch.setattr(mod, "note_structure_change", AsyncMock(return_value=True))
    return g


def _shares(g: Graph, key: str) -> set[str]:
    reads = {to.partition("/")[2] for frm, to, coll in g.edges if frm == f"records/{key}" and coll == INHERIT}
    belongs = {to.partition("/")[2] for frm, to, coll in g.edges if frm == f"records/{key}" and coll == BELONGS}
    listed = {frm.partition("/")[2] for frm, to, coll in g.edges if to == f"records/{key}" and coll == HIERARCHY}
    assert reads == belongs, "an inherit edge and its membership go together"
    return reads | listed


class _Connector:
    def __init__(self, answer: Any = None, error: Exception | None = None) -> None:  # noqa: ANN401
        self.asked: list[list[str]] = []
        self.answer, self.error = answer, error

    async def current_shared_groups(self, ids: list[str]) -> dict[str, list[str]]:
        self.asked.append(sorted(ids))
        if self.error:
            raise self.error
        return self.answer


@pytest.mark.asyncio
async def test_a_share_the_source_still_lists_stays_and_the_rest_go(graph: Graph) -> None:
    connector = _Connector({"F1": ["C-GEN", "C-SALES"]})   # un-shared from #finance while unlicensed

    assert await settle_shares_outside_window(connector, "c1", graph, FullSyncSeen(), WINDOW, _LOG) is True

    assert connector.asked == [["F1"]], "only a record outside the window that holds a share is asked about"
    assert _shares(graph, "f1") == {"general", "sales"}
    assert _shares(graph, "f2") == {"general"}
    assert _shares(graph, "f3") == {"general", "sales"}, "a record the sync read is not touched"
    mod.note_structure_change.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("connector", [object(), _Connector({})], ids=["no_reread", "not_listed"])
async def test_a_share_the_source_does_not_confirm_is_dropped_and_the_home_channel_kept(graph: Graph, connector: Any) -> None:  # noqa: ANN401
    assert await settle_shares_outside_window(connector, "c1", graph, FullSyncSeen(), WINDOW, _LOG) is True

    assert _shares(graph, "f1") == {"general"}
    assert _shares(graph, "f3") == {"general", "sales"}


@pytest.mark.asyncio
async def test_a_source_that_does_not_answer_keeps_every_share_and_the_limit(graph: Graph) -> None:
    before = set(graph.edges)
    connector = _Connector(error=RuntimeError("rate limited"))
    assert await settle_shares_outside_window(connector, "c1", graph, FullSyncSeen(), WINDOW, _LOG) is False
    assert graph.edges == before

    connector.error, connector.answer = None, {"F1": ["C-GEN", "C-SALES"]}
    assert await settle_shares_outside_window(connector, "c1", graph, FullSyncSeen(), WINDOW, _LOG) is True
    assert _shares(graph, "f1") == {"general", "sales"}, "the next full sync asks again"


@pytest.mark.asyncio
async def test_a_deleted_file_loses_every_share(graph: Graph) -> None:
    assert await settle_shares_outside_window(_Connector({"F1": []}), "c1", graph, FullSyncSeen(), WINDOW, _LOG) is True
    assert _shares(graph, "f1") == {"general"}


@pytest.mark.asyncio
async def test_without_a_window_nothing_is_read_or_dropped(graph: Graph) -> None:
    before = set(graph.edges)
    assert await settle_shares_outside_window(_Connector({}), "c1", graph, FullSyncSeen(), FullSyncCoverage(), _LOG) is True
    assert graph.edges == before
    mod.plan_missed.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_drop_keeps_the_limit(graph: Graph) -> None:
    graph.fail_delete = True
    assert await settle_shares_outside_window(_Connector({}), "c1", graph, FullSyncSeen(), WINDOW, _LOG) is False
    mod.note_structure_change.assert_awaited_once()   # part of it may have run
