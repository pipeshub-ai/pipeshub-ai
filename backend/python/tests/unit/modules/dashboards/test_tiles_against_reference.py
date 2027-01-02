"""Every tile of generated worlds, answered as the service answers it, is what the reference says each person must be
shown. A failure names the world's seed: ``DASHBOARD_SEED=<it> DASHBOARD_WORLDS=1`` repeats it alone."""

from __future__ import annotations

import contextlib
import datetime as dt
import os
from typing import Any

import pytest

from app.modules.dashboards import source
from app.modules.dashboards.contract import DefinitionRefused
from app.modules.dashboards.evaluator import Asked
from app.modules.retrieval.carried_fields import (
    CORE_FIELD_WRITERS,
    unwritten_by_connector,
)
from app.modules.retrieval.record_query import engine
from app.utils import clock
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.stand_in import WINDOW, first_window
from tests.unit.modules.dashboards.worlds import SPECIAL, TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import memory_store
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

WORLDS = int(os.environ.get("DASHBOARD_WORLDS", "200"))
SEED = int(os.environ.get("DASHBOARD_SEED", "7100"))
BATCHES = 8


def said_by_a_dashboard(first: int, how_many: int, step: int = 1) -> list[tuple[t.Case, Any]]:
    """The first worlds from ``first`` whose tile a definition can say: the reference also knows conditions that a
    dashboard refuses by name."""
    out = []
    seed = first
    while len(out) < how_many:
        case = t.generate_case(seed)
        with contextlib.suppress(DefinitionRefused):
            out.append((case, served.as_definition(case.tile)))
        seed += step
    return out


def stopped_runs(monkeypatch: pytest.MonkeyPatch, window: int) -> None:
    """Every run ends, out of time, after its first window; the question whether the person holds any role does not."""

    async def run(graph: Any, context: Any, query: Any, **kw: Any) -> Any:  # noqa: ANN401
        only_me = [c.model_dump(exclude_none=True) for c in query.where] == [{"person": {"ids": ["me"]}}]
        return await engine.run_record_query(
            graph, context, query, **(kw if only_me else {**kw, "window": window, "deadline_seconds": 0.0}))

    monkeypatch.setattr(source, "run_record_query", run)


@pytest.mark.timeout(2700)
@pytest.mark.parametrize("batch", range(BATCHES))
async def test_every_person_is_shown_what_the_reference_says(monkeypatch: pytest.MonkeyPatch, batch: int) -> None:
    wrong, seen = [], set()
    share = [n for n in range(WORLDS) if n % BATCHES == batch]
    # It stays one moment for all worlds: the seconds that answers wait add up to hours, and "today" would move with them.
    with served.serving(monkeypatch), clock.use_clock(int(w.NOW.timestamp() * 1000)):
        for case, definition in said_by_a_dashboard(SEED + batch, len(share), BATCHES):
            store = served.Store(case.records)
            for request in case.requests:
                for stop in (False, True):
                    walks = any(c.get("field") == "parent" and "in" in c for c in case.tile.where)
                    if stop and walks:
                        continue
                    read, left = first_window(case.records, case.tile, request, WINDOW) if stop else (None, False)
                    want = t.expected(case.records, case.tile, request, read=read, left=left)
                    with monkeypatch.context() as patched:
                        if stop:
                            stopped_runs(patched, WINDOW)
                        got = served.shown_in(await served.ask(store, Asked(definition, ("t1",)), request), case.tile)
                    want = served.as_far_as_said(want, got)
                    seen.add((got.status, got.reason))
                    if found := t.findings(got, want, case.records, case.tile, request):
                        wrong.append((case.seed, request, stop, found, got, want))
    assert not wrong, f"{len(wrong)} wrong; the first, of seed {wrong[0][0]}: {wrong[0][1:]}"
    assert len(share) < 20 or len(seen) >= 4, seen  # an evaluator that always gives one answer is caught


def test_the_same_worlds_in_a_real_store_come_from_sources_the_reference_speaks_of() -> None:
    """The reference has a value that its tickets lack as not known, as of a source that does not store it on every ticket. Of a
    source that does, the same ticket has none: written under that name, a world is counted rightly and is not what the
    reference says."""
    from tests.integration.graph_db.test_dashboard_tiles_real_backends import (
        CONNECTOR,  # it reads this module
    )

    said = memory_store.row(tickets("one", 1)[0])["connectorName"]
    assert CORE_FIELD_WRITERS
    other = {(app, connector.value, name) for app, connector in CONNECTOR.items() for name in CORE_FIELD_WRITERS
             if unwritten_by_connector(name, connector.value) != unwritten_by_connector(name, said)}
    assert not other


@pytest.mark.parametrize("name", SPECIAL)
async def test_the_worlds_in_which_a_careless_tile_misleads(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    world = SPECIAL[name]
    try:
        definition = served.as_definition(world.tile)
    except DefinitionRefused:
        assert name == "20 bars"  # a dashboard offers no grouping by parent
        return
    with served.serving(monkeypatch):
        body = await served.ask(served.Store(world.records), Asked(definition, ("t1",)), world.request)
    got = served.shown_in(body, world.tile)
    want = served.as_far_as_said(t.expected(world.records, world.tile, world.request), got)
    assert not t.findings(got, want, world.records, world.tile, world.request), (got, want)


async def test_what_does_not_fit_in_a_chart_is_said_and_what_has_no_number_is_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """Thirty months and thirty labels, one record more in each than in the one before, and four records with neither."""
    records = []
    for n in range(30):
        year, month = divmod(2024 * 12 + n, 12)
        records += tickets(f"m{n:02}", n + 1, due=dt.date(year, month + 1, 28), labels=(f"label-{n:02}",))
    for n, record in enumerate(records):
        record.points = None if n % 3 == 0 else float(n)
    records += tickets("none", 4, points=None)
    numbers = [r.points for r in records if r.points is not None]
    tile = {"title": "a", "width": "half", "query": "q"}
    definition = served.definition([
        {**tile, "type": "line", "group_by": {"month": "due"}}, {**tile, "type": "bar", "group_by": {"field": "labels"}},
        *({**tile, "type": "number", "measure": {"op": op, "field": "points"}} for op in ("sum", "avg", "min", "max")),
    ], {"q": (TICKETS,)})
    with served.serving(monkeypatch):
        body = await served.ask(served.Store(records), Asked(definition, tuple(f"t{n}" for n in range(1, 7))), t.Request(w.ADMIN))
    line, bar, *measured = body["tiles"]
    assert ([g["count"] for g in line["groups"]], line["groups"][0]["key"], line["groups"][-1]["key"]) == (
        list(range(11, 31)), "2024-11", "2026-06")
    assert (line["value"], line["olderRecords"], line["ungrouped"]) == (len(records), sum(range(1, 11)), 4)
    assert ([g["count"] for g in bar["groups"]], bar["otherGroups"], bar["ungrouped"]) == (list(range(30, 10, -1)), 10, 4)
    assert [m["value"] for m in measured] == [sum(numbers), sum(numbers) / len(numbers), min(numbers), max(numbers)]
    assert {m["withoutNumber"] for m in measured} == {len(records) - len(numbers)}
