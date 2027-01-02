"""What a store owes that returns ``apps_by_record`` or ``left_out`` (``IGraphDBProvider.get_entity_access_context``), on real
servers. No store returns them yet, so each is wrapped: its own context, with apps taken out of the lists and named apart. Its
access check, its scan and its grants are its own.

The worlds, the reference and the servers are those of ``test_dashboard_tiles_real_backends.py``."""

from __future__ import annotations

import asyncio
import dataclasses
import os
from functools import partial
from typing import TYPE_CHECKING, Any

import pytest

from app.modules.dashboards.evaluator import Asked, answer
from app.modules.dashboards.limits import Limits
from app.modules.dashboards.source import RecordsSource
from app.utils import clock
from tests.integration.graph_db.test_dashboard_tiles_real_backends import (
    Written,
    roles_are_known,
    store,  # noqa: F401 - the servers
    written,
)
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.test_tiles_against_reference import (
    said_by_a_dashboard,
)
from tests.unit.modules.dashboards.worlds import tickets
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [
    pytest.mark.integration, pytest.mark.timeout(3000),
    pytest.mark.parametrize("store", ["neo4j", "arango", "postgres", "postgres_kg"], indirect=True),
]

WORLDS = int(os.environ.get("DASHBOARD_WORLDS", "6"))
SEED = int(os.environ.get("DASHBOARD_SEED", "61300"))
AT_ONCE = 4
EVERY_APP = (w.RECORD_LEVEL_APP, w.APP_LEVEL_APP, w.DEMO_APP)


class ByRecord:
    """``graph``, whose context lists none of ``apps`` and names them as apps to read record by record."""

    def __init__(self, graph: IGraphDBProvider, apps: frozenset[str], *, left_out: bool = False) -> None:
        self._graph, self._apps, self._left_out = graph, apps, left_out

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._graph, name)

    async def get_entity_access_context(self, *args: Any, **kw: Any) -> dict[str, Any] | None:  # noqa: ANN401
        found = await self._graph.get_entity_access_context(*args, **kw)
        if not found:
            return found
        # None of the containers is given either: only the check says which are open.
        return {**found, "apps": [a for a in found["apps"] if a["id"] not in self._apps],
                "apps_by_record": [a for a in found["apps"] if a["id"] in self._apps],
                "record_group_ids": [], "left_out": self._left_out}


def _wrapped(world: Written, *, left_out: bool = False) -> Written:
    graph = ByRecord(world.graph, frozenset(map(world.id, EVERY_APP)), left_out=left_out)
    return dataclasses.replace(world, graph=graph)  # type: ignore[arg-type]


async def test_every_person_is_shown_what_the_reference_says(store: IGraphDBProvider) -> None:  # noqa: F811
    """The same numbers as from the lists: the check decides each record and container, its grants cover the apps, and the scan
    finds all their records by the app's id."""
    cases = [c for c in said_by_a_dashboard(SEED, WORLDS + WORLDS // 5 + 1) if roles_are_known(c[0])][:WORLDS]
    values = 0

    async def wrong(case: t.Case, definition: Any) -> list[Any]:  # noqa: ANN401
        nonlocal values
        out = []
        async with written(store, case.records) as listed:
            world = _wrapped(listed)
            for request in case.requests:
                got = await answer(
                    Asked(world.asked(definition), ("t1",)), lambda request=request: world.viewer(request), Limits(served.Leases()),
                    org_id=world.org, user_id=world.id(request.asker), started=clock.monotonic())
                shown = served.shown_in(world.said(got.body), case.tile)
                want = served.as_far_as_said(t.expected(case.records, case.tile, request), shown)
                values += bool(want.total)
                if found := t.findings(shown, want, case.records, case.tile, request):
                    out.append((case.seed, request, found, shown, want))
        return out

    found = []
    for start in range(0, len(cases), AT_ONCE):
        found += [f for some in await asyncio.gather(*(wrong(*c) for c in cases[start:start + AT_ONCE])) for f in some]
    assert not found, f"{len(found)} wrong; the first, of seed {found[0][0]}: {found[0][1:]}"
    assert values or WORLDS < 5


@pytest.mark.parametrize("folded", [True, False])
async def test_a_count_says_that_something_was_left_out(store: IGraphDBProvider, folded: bool) -> None:  # noqa: F811
    async with written(store, tickets("team", 3)) as listed:
        said = []
        for label in ("", "nobody writes this"):
            where = ({"field": "record_type", "in": ["TICKET"]}, *([{"field": "labels", "in": [label]}] if label else []))
            world = _wrapped(listed, left_out=True)
            definition = served.definition([{"type": "number", "title": "a", "width": "half", "query": "q"}], {"q": where})
            got = await answer(Asked(definition, ("t1",)), lambda world=world: world.viewer(t.Request(w.ADMIN)), Limits(served.Leases()),
                               org_id=world.org, user_id=world.id(w.ADMIN), started=clock.monotonic(),
                               source_of=partial(RecordsSource, folded=folded))
            (tile,) = got.body["tiles"]
            said.append((tile["status"], tile["reason"], tile["value"], tile.get("leftOut")))
    assert said == [("partial", "at_least", 3, True), ("partial", "unfinished", None, True)]
