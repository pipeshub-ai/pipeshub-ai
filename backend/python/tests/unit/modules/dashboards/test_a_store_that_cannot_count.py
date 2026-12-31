"""On a graph store that does not serve the record query every tile says so, at once, in both routes and whatever it asks for: no number, no error, no wait and
nothing read."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.utils import clock
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.web import Service, web
from tests.unit.modules.dashboards.worlds import TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from app.services.graph_db.common.record_query_rows import RecordCandidates

TILE = {"title": "a", "width": "half", "query": "q"}
TILES = [
    {**TILE, "type": "number"}, {**TILE, "type": "number", "measure": {"op": "avg", "field": "points"}},
    {**TILE, "type": "bar", "group_by": {"person_role": "assignee"}}, {**TILE, "type": "line", "group_by": {"month": "due"}},
    {**TILE, "type": "table", "columns": ["title"], "sort": "newest", "rows": 5},
]
QUERIES = {
    "no key": (TICKETS,), "me": ({"person": {"role": "assignee", "ids": ["me"]}},),
    "another person": ({"person": {"role": "assignee", "ids": [w.COLLEAGUE]}},),
    "a container": ({"field": "container", "in": ["c-team"]},), "one that names nothing": ({"field": "container", "in": ["c-nothing"]},),
    "a parent": ({"field": "parent", "in": ["t-000"]},),
}


class CannotCount(served.Store):
    """As a provider that has only stubs for the record query."""

    def __init__(self) -> None:
        super().__init__(tickets("t", 5))
        self.served = False

    async def get_record_query_candidates(self, *_: Any, **__: Any) -> RecordCandidates:  # noqa: ANN401
        raise NotImplementedError


@pytest.mark.parametrize("asked", QUERIES)
async def test_every_tile_says_that_it_cannot_be_counted_here(monkeypatch: pytest.MonkeyPatch, asked: str) -> None:
    definition = served.definition(TILES, {"q": QUERIES[asked]}).data
    store = CannotCount()
    with web(monkeypatch) as leases:
        service = Service(store)
        began = clock.monotonic()
        described = await service.post("describe", {"definition": definition, "timezone": "UTC"})
        evaluated = await service.post("evaluate", {
            "definition": definition, "timezone": "UTC", "tiles": [f"t{n + 1}" for n in range(len(TILES))]})
        assert clock.monotonic() == began
        assert not leases.places("quiet")
    assert (described.status_code, evaluated.status_code) == (200, 200)
    assert described.json()["tiles"] == [
        {"tile": f"t{n + 1}", "status": "unsupported", "reason": "store_cannot_answer"} for n in range(len(TILES))]
    assert described.json()["names"] == []
    for tile in evaluated.json()["tiles"]:
        assert (tile["status"], tile["reason"], tile["value"]) == ("unsupported", "store_cannot_answer", None)
        assert not {"total", "lowerBound", "rows", "groups"} & set(tile)
    assert "sources" not in evaluated.json()
    assert not store.counters.scans
    assert not store.counters.row_reads
