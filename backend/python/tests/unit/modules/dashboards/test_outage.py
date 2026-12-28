"""A store that does not answer never looks like an answer: no zero, no empty list, no "ok"."""

from __future__ import annotations

import os
import random
from typing import Any

import pytest

from app.modules.dashboards.limits import ANSWER_SECONDS, KEYED_SECONDS
from app.modules.dashboards.result import RunOutcome, ViewerFacts, tile_result
from app.modules.demo_data import access as demo
from app.utils import clock
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.at_random import Traced, dashboard, five_people
from tests.unit.modules.dashboards.test_tile_result import NO_RESULT, TILES
from tests.unit.modules.dashboards.web import Service, web
from tests.unit.modules.dashboards.worlds import TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import world as w

# Dashboards whose every read fails in turn; the nightly job asks for more.
OUTAGES = int(os.environ.get("DASHBOARD_OUTAGES", "8"))


@pytest.mark.parametrize("ended", NO_RESULT)
@pytest.mark.parametrize("tile", TILES)
@pytest.mark.parametrize("facts", [ViewerFacts(), ViewerFacts(needs_me=True, caller_holds_role="no"),
                                   ViewerFacts(keys="others_all_visible"), ViewerFacts(keys="others")])
def test_a_run_without_a_result_shows_no_number(ended: str, tile: str, facts: ViewerFacts) -> None:
    got = tile_result(RunOutcome(ended), TILES[tile], facts)
    assert got.status != "ok"
    assert (got.value, got.total, got.lower_bound, got.groups, got.rows) == (None, None, None, (), ())


# --- the store behind the service ---------------------------------------------------------------------------------------

def _is_no_untruth(tile: dict[str, Any], truth: dict[str, Any]) -> bool:
    """Of a tile answered while a read failed, beside the same tile when none did."""
    told = {k: v for k, v in tile.items() if k not in ("sentence", "nextPageMark")}
    if tile["status"] == "ok":
        return told == {k: v for k, v in truth.items() if k not in ("sentence", "nextPageMark")}
    at_most = truth.get("total") or truth.get("lowerBound") or 0
    if tile["value"] is not None:
        return tile["reason"] in ("at_least", "source_unsettled") and tile["value"] <= at_most
    return tile.get("lowerBound", 0) <= at_most


@pytest.mark.timeout(2700)
@pytest.mark.parametrize("how", ["raise", "hang"])
async def test_no_read_that_fails_makes_a_number(monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    """Every read of the store in turn, over dashboards drawn at random: a tile then shows its true number, a part that says
    it is one, or none; and the answer is not late and keeps no place."""
    five_people(monkeypatch)
    tried = 0
    for seed in range(7300, 7300 + OUTAGES):
        rng = random.Random(seed)
        records = w.generate_work(seed)
        data = dashboard(rng, records)
        with web(monkeypatch) as leases:
            async def ask(store: Traced, group: dict[str, Any]) -> Any:  # noqa: ANN401
                leases.held.clear()
                demo.clear_caches()
                return await Service(store).post("evaluate", {
                    "definition": data, "timezone": "UTC", "tiles": group["tiles"], "askedByPerson": True}, who=w.RESTRICTED)  # noqa: B023

            described = await Service(Traced(records)).post("describe", {"definition": data, "timezone": "UTC"}, who=w.RESTRICTED)
            for group in described.json()["requests"]:
                whole = Traced(records)
                truth = (await ask(whole, group)).json()["tiles"]
                for at, step in enumerate(whole.calls):
                    began = clock.monotonic()
                    got = await ask(Traced(records, at=at, how=how), group)
                    assert got.status_code == 200, (seed, step)
                    assert clock.monotonic() - began <= (KEYED_SECONDS if group["keyed"] else ANSWER_SECONDS) + 0.001, (seed, step)
                    assert not leases.places("answers"), (seed, step)
                    for tile, true in zip(got.json()["tiles"], truth, strict=True):
                        assert _is_no_untruth(tile, true), (seed, step, tile, true)
                    tried += 1
    assert tried > 10 * OUTAGES


ODD = [
    ("points", float("nan")), ("points", float("inf")), ("points", float("-inf")), ("points", 1.7e308), ("points", -0.0),
    ("updated", 253_402_300_800_000), ("updated", -62_135_596_800_001), ("updated", 10**18), ("updated", 0),
    ("name", None), ("name", "\u202e x"),
]


@pytest.mark.parametrize(("what", "value"), ODD)
async def test_one_odd_record_costs_no_more_than_itself(monkeypatch: pytest.MonkeyPatch, what: str, value: Any) -> None:  # noqa: ANN401
    """Two of four records hold something no source should have sent. Every tile is answered, a number is made of the numbers
    there are, and a cell that cannot be shown is empty."""
    records = tickets("t", 4, points=2.0)
    for record in records[:2]:
        setattr(record, what, value)
    number, table = {"type": "number", "title": "a", "width": "half", "query": "q"}, {"type": "table", "title": "a", "width": "full", "query": "q"}
    tiles = [
        number, *({**number, "measure": {"op": op, "field": "points"}} for op in ("sum", "avg", "min", "max")),
        {**table, "columns": ["title", "points", "due", "updated"], "sort": "newest", "rows": 10},
        {**table, "columns": ["title"], "sort": "due asc", "rows": 1},
        {"type": "line", "title": "a", "width": "half", "query": "q", "group_by": {"month": "due"}},
    ]
    body = {"definition": served.definition(tiles, {"q": (TICKETS,)}).data, "timezone": "UTC", "tiles": [f"t{n + 1}" for n in range(len(tiles))]}
    with web(monkeypatch) as leases:
        got = await Service(served.Store(records)).post("evaluate", body)
        assert not leases.places("answers")
    assert got.status_code == 200
    count, total, average, smallest, largest, rows, *_ = said = got.json()["tiles"]
    assert {tile["status"] for tile in said} == {"ok"}, said
    assert (count["value"], len(rows["rows"])) == (4, 4)
    if what == "points" and value != 0:
        assert [tile["value"] for tile in (total, average, smallest, largest)] == [4, 2, 2, 2]
        assert {tile["withoutNumber"] for tile in (total, average, smallest, largest)} == {2}
        assert [row["cells"]["points"] for row in rows["rows"]].count(2) == 2
    if what == "updated" and value > 10**14:
        assert [row["cells"]["updated"] for row in rows["rows"]].count(None) == 2
