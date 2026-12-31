"""Tiles over what a source tells only in part: people it does not name on every record, and the facts of its pull requests."""

from __future__ import annotations

from typing import Any

import pytest

from app.config.constants.arangodb import EntityRelations
from app.models.entities import RecordType
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.web import Service, web
from tests.unit.modules.dashboards.worlds import tickets
from tests.unit.modules.retrieval.record_query_reference import world as w

TILE = {"title": "a", "width": "half", "query": "q"}
TILES = [
    {**TILE, "type": "number"}, {**TILE, "type": "bar", "group_by": {"field": "labels"}},
    {**TILE, "type": "table", "columns": ["title", "labels", "resolved"], "sort": "newest", "rows": 2},
    {**TILE, "type": "line", "group_by": {"month": "resolved"}},
]
RESOLVED = 1_700_000_000_000


async def _shown(monkeypatch: pytest.MonkeyPatch, store: served.Store, where: Any) -> list[dict[str, Any]]:  # noqa: ANN401
    body = {"definition": served.definition(TILES, {"q": where}).data, "timezone": "UTC", "tiles": [f"t{n + 1}" for n in range(len(TILES))]}
    with web(monkeypatch):
        got = await Service(store).post("evaluate", body)
    assert got.status_code == 200, got.text
    return got.json()["tiles"]


async def test_who_commented_is_counted_as_at_least_that_many(monkeypatch: pytest.MonkeyPatch) -> None:
    """No source names every commenter of every record, however long one waits: the count says that it may be short, and never
    that something is being read again."""
    mine = tickets("mine", 3, people=[w.person_on(EntityRelations.COMMENTED_BY.value, w.ADMIN)])
    number, bar, table, line = await _shown(
        monkeypatch, served.Store([*mine, *tickets("other", 2)]), ({"person": {"role": "commenter", "ids": ["me"]}},))
    for tile in (number, bar, table):
        assert (tile["status"], tile["reason"], tile["value"]) == ("partial", "at_least", 3), tile
    assert len(table["rows"]) == 2
    # Which months the missing ones are in is not known: a line would show a fall that may not be there.
    assert (line["status"], line["value"], line["lowerBound"]) == ("partial", None, 3)
    assert "groups" not in line


class PullRequests(served.Store):
    """Its records are pull requests, merged at the times given; None: one that is still open."""

    def __init__(self, merged: list[int | None]) -> None:
        super().__init__([w.as_file(r, RecordType.PULL_REQUEST.value) for r in tickets("pull", len(merged))])
        self._merged = dict(zip(self.records, merged, strict=True))

    async def get_record_query_rows(self, *args: Any, **kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return [{**row, "pullRequest": {"status": "MERGED" if at else "OPEN", "stateCategory": "done" if at else "open",
                                        "labels": ["fix"], "mergedAt": at}}
                for row in await super().get_record_query_rows(*args, **kw) for at in (self._merged[row["_key"]],)]


@pytest.mark.parametrize("odd", [253_402_300_800_000, 10**18, -62_135_596_800_001])
async def test_a_pull_request_with_a_date_beyond_any_calendar_costs_its_own_cell(monkeypatch: pytest.MonkeyPatch, odd: int) -> None:
    where = ({"field": "record_type", "in": [RecordType.PULL_REQUEST.value]},)
    number, bar, table, line = await _shown(monkeypatch, PullRequests([odd, RESOLVED]), where)
    assert [tile["status"] for tile in (number, bar, table, line)] == ["ok"] * 4
    assert [(g["key"], g["count"]) for g in bar["groups"]] == [("fix", 2)]
    assert sorted(str(row["cells"].get("resolved")) for row in table["rows"]) == ["2023-11-14T22:13:20Z", "None"]
    assert ([(g["key"], g["count"]) for g in line["groups"]], line["ungrouped"]) == ([("2023-11", 1)], 1)
