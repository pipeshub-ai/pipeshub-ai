"""People ask for one dashboard at the same time, over and over: each gets their own numbers and never another's. And one
who may open less than a moment ago is shown no more than that."""

from __future__ import annotations

import asyncio
import random
from typing import Any

import pytest

from app.modules.demo_data.access import preference_key
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.at_random import (
    FIVE,
    Traced,
    dashboard,
    five_people,
)
from tests.unit.modules.dashboards.test_tiles_against_reference import (
    said_by_a_dashboard,
)
from tests.unit.modules.dashboards.web import Service, web
from tests.unit.modules.dashboards.worlds import TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

ROUNDS = 200
# Between two worlds the minute's runs run out, as they would for a person.
_ROUNDS_A_WORLD = 10


async def test_two_people_at_once_each_get_their_own(monkeypatch: pytest.MonkeyPatch) -> None:
    differed = 0
    with web(monkeypatch):
        for case, definition in said_by_a_dashboard(9000, ROUNDS // _ROUNDS_A_WORLD):
            # Scans of both are open at the same time, and end in either order.
            service = Service(served.Store(case.records, slow=lambda _: 0.01))
            people = [t.Request(request.asker, zone) for request, zone in zip(case.requests, ("UTC", "Pacific/Auckland"), strict=False)]
            want = [t.expected(case.records, case.tile, request) for request in people]
            differed += want[0] != want[1]
            body = {"definition": definition.data, "tiles": ["t1"], "askedByPerson": True}
            for turn in range(_ROUNDS_A_WORLD):
                order = people if turn % 2 else people[::-1]
                got = await asyncio.gather(*(service.post("evaluate", {**body, "timezone": p.zone}, who=p.asker) for p in order))
                shown = dict(zip((p.asker for p in order), (served.shown_in(g.json(), case.tile) for g in got), strict=True))
                for person, wanted in zip(people, want, strict=True):
                    mine = shown[person.asker]
                    assert not t.findings(mine, served.as_far_as_said(wanted, mine), case.records, case.tile, person), case.seed
            await asyncio.sleep(61)
    assert differed > 5  # worlds in which both see the same would prove nothing


def _told(got: Any) -> tuple[int, dict[str, Any]]:  # noqa: ANN401
    body = got.json()
    body.pop("now", None)
    for tile in body.get("tiles", ()):
        # A mark is sealed anew each time, and a sentence is left out when the numbers are ready before the names.
        tile.pop("nextPageMark", None)
        tile.pop("sentence", None)
    return got.status_code, body


@pytest.mark.parametrize("many", [2, 5])
async def test_people_at_once_get_what_they_get_alone(monkeypatch: pytest.MonkeyPatch, many: int) -> None:
    """Whole dashboards drawn at random, through two processes over one store whose reads end in any order."""
    five_people(monkeypatch)
    compared = differed = 0
    for seed in range(5600, 5620):
        rng = random.Random(seed)
        records = w.generate_work(seed)
        data, people = dashboard(rng, records), rng.sample(FIVE, many)
        settings = served.config()
        for person in people:
            settings.values[preference_key(w.ORG, person)] = {"include": rng.random() < 0.5}
        with monkeypatch.context() as patched, web(patched) as leases:
            quiet = Service(served.Store(records), settings=settings)
            asked = {"definition": data, "timezone": "UTC", "askedByPerson": True}
            groups = (await quiet.post("describe", {"definition": data, "timezone": "UTC"}, who=people[0])).json()["requests"][:2]
            asks = [(person, n) for person in people for n in range(len(groups))]
            alone = {}
            for person, n in asks:
                leases.held.clear()
                alone[person, n] = _told(await quiet.post("evaluate", {**asked, "tiles": groups[n]["tiles"]}, who=person))
            leases.held.clear()
            store = Traced(records, pace=lambda rng=rng: rng.random() * 0.05)
            two = [Service(store, settings=settings) for _ in range(2)]
            rng.shuffle(asks)
            got = await asyncio.gather(*(
                two[k % 2].post("evaluate", {**asked, "tiles": groups[n]["tiles"]}, who=person) for k, (person, n) in enumerate(asks)))
            for ask, answer in zip(asks, got, strict=True):
                assert _told(answer) == alone[ask], (seed, ask)
                compared += 1
            differed += len({str(alone[person, 0]) for person in people}) > 1
    assert (compared > 40, differed > 8) == (True, True), (compared, differed)


async def test_who_was_moved_out_is_shown_nothing_more(monkeypatch: pytest.MonkeyPatch) -> None:
    """Between two looks the person leaves the group that opened a container to them. The mark of the next page, taken
    before, opens nothing either."""
    records = tickets("team", 7, direct=frozenset(), inherits=True)
    table = {"type": "table", "title": "a", "width": "full", "query": "q", "columns": ["title"], "sort": "newest", "rows": 2}
    number = {"type": "number", "title": "a", "width": "half", "query": "q"}
    for where in ((TICKETS,), (TICKETS, {"field": "container", "in": ["c-team"]})):
        body = {"definition": served.definition([table, number], {"q": where}).data, "timezone": "UTC", "tiles": ["t1", "t2"]}
        with monkeypatch.context() as patched, web(patched):
            service = Service(served.Store(records))
            first = (await service.post("evaluate", body, who=w.RESTRICTED)).json()["tiles"]
            assert first[1]["value"] == 7
            patched.setitem(w.MEMBER_OF, w.RESTRICTED, ())
            again = await service.post(
                "evaluate", {**body, "pageMarks": [{"tile": "t1", "mark": first[0]["nextPageMark"]}]}, who=w.RESTRICTED)
            described = await service.post("describe", {"definition": body["definition"], "timezone": "UTC"}, who=w.RESTRICTED)
        assert all(not tile.get("rows") and not tile["value"] and "lowerBound" not in tile for tile in again.json()["tiles"])
        assert all(name["name"] is None for name in described.json()["names"])
        assert "team" not in again.text
