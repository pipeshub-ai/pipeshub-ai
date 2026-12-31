"""What a person cannot open changes nothing they are told. Dashboards drawn at random are answered over a world, over that
world without the records the person cannot open, and with every key they are not shown renamed to one that names nothing:
status, headers, body and the moment of sending are the same. No reference takes part, so a rule that the reference and the
service share cannot hide here."""

from __future__ import annotations

import os
import random
from typing import Any

import pytest

from app.api.middlewares.auth import KNOWLEDGE_LIMIT_CLAIM
from app.utils import clock
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.at_random import (
    FIVE,
    dashboard,
    five_people,
    with_keys_renamed,
)
from tests.unit.modules.dashboards.web import Service, web
from tests.unit.modules.dashboards.worlds import TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import world as w

# The nightly job asks for more; a failure names its world, as in test_tiles_against_reference.py.
WORLDS = int(os.environ.get("DASHBOARD_DRAWN_WORLDS", "80"))
SEED = int(os.environ.get("DASHBOARD_SEED", "8800"))
PARTS = 8


async def _sent(service: Service, path: str, body: dict[str, Any], who: str) -> tuple[Any, ...]:
    """Everything the person can see of an answer, page marks but for their length: those are sealed anew each time."""
    began = clock.monotonic()
    got = await service.post(path, body, who=who)
    said = got.json()
    for tile in said.get("tiles", ()):
        if "nextPageMark" in tile:
            tile["nextPageMark"] = len(tile["nextPageMark"])
    for name in said.get("names", ()):
        del name["id"]
    said.pop("now", None)
    return got.status_code, dict(got.headers), said, round(clock.monotonic() - began, 6)


def _not_shown(records: list[w.Record], who: str) -> dict[tuple[str, str], str]:
    """Every key ``who`` is not shown, and one of the same length that names nothing in its place."""
    openable = w.readable_ids(records, who)
    seen = {a for r in records if r.id in openable for p in r.people for a in w.same_person(p["id"])} | w.same_person(who)
    hidden = [("container", c) for c in w.CONTAINERS if not w.reaches_container(c, who)]
    hidden += [("container", app) for app in w.APP_LEVEL_APPS if app not in w.APP_GRANTS[who]]
    hidden += [("parent", r.id) for r in records if r.id not in openable]
    hidden += [("person", p) for p in w.EMAILS if p not in seen]
    return {(kind, key): f"{n:x}".rjust(len(key), "0") for n, (kind, key) in enumerate(hidden)}


@pytest.mark.timeout(2700)
@pytest.mark.parametrize("part", range(PARTS))
async def test_what_cannot_be_opened_changes_nothing(monkeypatch: pytest.MonkeyPatch, part: int) -> None:
    five_people(monkeypatch)
    nothing = shown = 0
    for seed in range(SEED + part, SEED + WORLDS, PARTS):
        rng = random.Random(seed)
        records = w.generate_work(seed)
        data = dashboard(rng, records)
        sample, claims = rng.random() < 0.4, {}
        if rng.random() < 0.2:
            claims[KNOWLEDGE_LIMIT_CLAIM] = {
                "apps": [rng.choice((w.RECORD_LEVEL_APP, w.APP_LEVEL_APP, "app-nowhere"))], "recordGroups": [], "records": []}
        for who in FIVE:
            settings = served.config(include_demo=sample, asker=who)
            here = served.Store(w.with_canaries(records, who))
            renamed = with_keys_renamed(data, _not_shown(records, who))
            with monkeypatch.context() as patched, web(patched) as leases:
                worlds = [(Service(store, settings=settings, **claims), {"definition": asked, "timezone": "UTC"})
                          for store, asked in ((here, data), (served.Store(w.without_unreadable(records, who)), data), (here, renamed))]
                described = [await _sent(service, "describe", body, who) for service, body in worlds]
                assert described[0] == described[1] == described[2], (seed, who)
                assert described[0][0] == 200
                for group in described[0][2]["requests"]:
                    leases.held.clear()
                    got = [await _sent(service, "evaluate", {**body, "tiles": group["tiles"], "askedByPerson": True}, who)
                           for service, body in worlds]
                    assert got[0] == got[1] == got[2], (seed, who, group)
                    said = str(got[0][2])
                    for container in w.CONTAINERS:
                        if w.reaches_container(container, who):
                            said = said.replace(container, "")
                    assert w.SENTINEL not in said, (seed, who)
                    nothing += sum(tile["reason"] == "nothing_visible" for tile in got[0][2]["tiles"])
                    shown += sum(tile["value"] is not None for tile in got[0][2]["tiles"])
    assert WORLDS < 40 or (nothing > 10 and shown > 50), (nothing, shown)


@pytest.mark.parametrize("beside", [["c-team"], ["c-app"], ["c-team", "c-app"]])
async def test_a_container_they_are_not_shown_adds_nothing_beside_one_they_are(monkeypatch: pytest.MonkeyPatch, beside: list[str]) -> None:
    """Their own records below it, shared with them one by one, are found without naming it; naming it finds nothing more,
    as naming nothing does."""
    asker = w.ADMIN
    records = [*tickets("team", 2), *tickets("whole", 3, app=w.APP_LEVEL_APP, container="c-app"),
               *tickets("below", 4, container="c-closed", direct=frozenset({asker}))]
    monkeypatch.setitem(w.CONTAINERS, "c-closed", w.Container("c-closed", None, frozenset()))
    number = {"type": "number", "title": "a", "width": "half", "query": "q"}
    values = []
    with web(monkeypatch):
        service = Service(served.Store(records))
        for more in ([], ["c-closed"], ["c-nothing"]):
            definition = served.definition([number], {"q": (TICKETS, {"field": "container", "in": [*beside, *more]})}).data
            _, _, said, _ = await _sent(service, "evaluate", {"definition": definition, "timezone": "UTC", "tiles": ["t1"]}, asker)
            values.append(said["tiles"][0]["value"])
    assert values == [2 * ("c-team" in beside) + 3 * ("c-app" in beside)] * 3
