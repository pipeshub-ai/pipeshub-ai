"""A collection, or any other source as a whole, named where a dashboard names a container: it is an app, not a container
inside one. Whoever can open it is counted what lies in it; to anybody else it is any id that names nothing."""

from __future__ import annotations

import dataclasses
import json
import random
from typing import Any

import pytest

from app.modules.dashboards.evaluator import Asked
from app.modules.dashboards.limits import KEYED_SECONDS
from app.modules.demo_data import access as demo
from app.utils import clock
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.at_random import Traced
from tests.unit.modules.dashboards.test_tiles_against_reference import (
    said_by_a_dashboard,
)
from tests.unit.modules.dashboards.web import Service, web
from tests.unit.modules.dashboards.worlds import TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

SEED, WORLDS = 94_000, 80
COLLECTION, TRACKER = w.APP_LEVEL_APP, w.RECORD_LEVEL_APP
RECORDS = [
    *tickets("inside", 7, app=COLLECTION, container="c-app", points=2), *tickets("team", 5, points=1),
    *tickets("closed", 3, container="c-break", direct=frozenset(), inherits=True)]
NUMBER = {"type": "number", "title": "a", "width": "half", "query": "q"}


def _in(*ids: str) -> dict[str, Any]:
    return {"field": "container", "in": list(ids)}


def _body(*where: dict[str, Any], shapes: tuple[dict[str, Any], ...] = (NUMBER,), **said: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"definition": served.definition(list(shapes), {"q": where}).data, "timezone": "UTC", **said}


async def _tiles(service: Service, *where: dict[str, Any], who: str = w.ADMIN, tiles: tuple[dict[str, Any], ...] = (NUMBER,)) -> list[Any]:
    refs = [f"t{n + 1}" for n in range(len(tiles))]
    got = await service.post("evaluate", {**_body(*where, shapes=tiles), "tiles": refs}, who=who)
    assert got.status_code == 200, got.text
    return got.json()["tiles"]


async def test_a_collection_the_person_can_open_is_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every kind of tile, alone and with other conditions; the sentence has its name, and the answer does not wait."""
    tiles = (NUMBER, {**NUMBER, "measure": {"op": "sum", "field": "points"}},
             {"type": "table", "title": "a", "width": "full", "query": "q", "columns": ["title"], "sort": "newest", "rows": 50},
             {"type": "bar", "title": "a", "width": "half", "query": "q", "group_by": {"field": "status"}})
    with web(monkeypatch):
        service = Service(served.Store(RECORDS))
        began = clock.monotonic()
        count, total, table, bar = await _tiles(service, _in(COLLECTION), tiles=tiles)
        assert clock.monotonic() - began == 0
        with_more = (await _tiles(service, TICKETS, _in(COLLECTION), {"field": "points", "from": 3}))[0]
        described = (await service.post("describe", _body(_in(COLLECTION)))).json()
    assert [(tile["status"], tile["value"]) for tile in (count, total, table, bar)] == [("ok", 7), ("ok", 14), ("ok", 7), ("ok", 7)]
    assert {row["id"].split("-")[0] for row in table["rows"]} == {"inside"}
    assert (with_more["status"], with_more["value"]) == ("ok", 0)
    assert {"text": "All", "kind": "container"} in count["sentence"]
    assert (described["names"], described["tiles"][0]["namesNothingYouCanOpen"]) == (
        [{"kind": "container", "id": COLLECTION, "name": "All"}], False)


async def test_of_a_source_whose_records_open_one_by_one_only_those_are_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    with web(monkeypatch):
        service = Service(served.Store(RECORDS))
        got = {who: (await _tiles(service, _in(TRACKER), who=who))[0]["value"] for who in (w.ADMIN, w.RESTRICTED)}
        both = (await _tiles(service, _in(TRACKER, COLLECTION)))[0]["value"]
    assert (got, both) == ({w.ADMIN: 8, w.RESTRICTED: 5}, 15)


@pytest.mark.parametrize("beside", [[], ["c-team"], [TRACKER]])
@pytest.mark.parametrize("path", ["evaluate", "describe"])
async def test_a_hidden_collection_and_an_id_that_names_nothing_are_one_answer(
    monkeypatch: pytest.MonkeyPatch, path: str, beside: list[str],
) -> None:
    """Alone and beside a place they are shown, whatever read of the store fails or takes its time."""
    with web(monkeypatch) as leases:
        async def told(key: str, **how: Any) -> Any:  # noqa: ANN401
            leases.held.clear()
            demo.clear_caches()
            store, began = Traced(RECORDS, **how), clock.monotonic()
            got = await Service(store).post(path, _body(_in(*beside, key), **({"tiles": ["t1"]} if path == "evaluate" else {})), who=w.NO_ACCESS)
            said = {**got.json(), "now": None}
            return got.status_code, json.dumps(said).replace(key, "KEY"), round(clock.monotonic() - began, 6), store.calls

        whole = await told(COLLECTION)
        assert whole == await told("app-xxx")
        assert whole[2] == KEYED_SECONDS
        assert beside or path == "describe" or json.loads(whole[1])["tiles"][0]["reason"] == "nothing_visible"
        for at in range(len(whole[3])):
            for how in ("raise", "hang"):
                assert await told(COLLECTION, at=at, how=how) == await told("app-xxx", at=at, how=how), (at, how)
        for seconds in (0.05, 0.7):
            assert await told(COLLECTION, pace=lambda s=seconds: s) == await told("app-xxx", pace=lambda s=seconds: s)


async def test_sample_data_that_is_off_is_no_collection_of_theirs(monkeypatch: pytest.MonkeyPatch) -> None:
    records = [*RECORDS, *tickets("sample", 2, app=w.DEMO_APP, container="c-demo")]
    asked = Asked(served.as_definition(t.Tile(t.NUMBER, (_in(w.DEMO_APP),))), ("t1",))
    with served.serving(monkeypatch):
        said = [(await served.ask(served.Store(records), asked, t.Request(w.ADMIN, demo_on=on)))["tiles"][0] for on in (False, True)]
    assert [(tile["reason"], tile["value"]) for tile in said] == [("nothing_visible", None), (None, 2)]


async def test_generated_worlds_are_counted_as_the_reference_says(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every tile of the reference's worlds with whole apps, containers and ids that name nothing where a container goes."""
    seen: set[tuple[str, str | None]] = set()
    counted = 0
    with served.serving(monkeypatch), clock.use_clock(int(w.NOW.timestamp() * 1000)):
        for case, _ in said_by_a_dashboard(SEED, WORLDS):
            rng = random.Random(case.seed)
            ids = rng.choice(([COLLECTION], [TRACKER], [w.DEMO_APP, COLLECTION], [COLLECTION, "c-team"], [TRACKER, "no-such"]))
            tile = dataclasses.replace(case.tile, where=(*(c for c in case.tile.where if c.get("field") != "container"), _in(*ids)))
            asked, store = Asked(served.as_definition(tile), ("t1",)), served.Store(case.records)
            for request in case.requests:
                got = served.shown_in(await served.ask(store, asked, request), tile)
                want = served.as_far_as_said(t.expected(case.records, tile, request), got)
                assert not t.findings(got, want, case.records, tile, request), (case.seed, ids, request, got, want)
                seen.add((got.status, got.reason))
                counted += bool(got.value)
    assert counted > WORLDS // 2
    assert {("ok", None), ("partial", "nothing_visible"), ("unsupported", None)} <= seen


# --- a collection and a folder in one condition ---------------------------------------------------------------------------------

async def test_a_collection_and_a_folder_in_one_condition_are_said_not_to_be_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    """One question cannot ask for both. A stored dashboard says so on the tile; nothing is counted and nothing silenced."""
    store = served.Store(RECORDS)
    with web(monkeypatch) as leases:
        service = Service(store)
        (tile,) = await _tiles(service, _in(COLLECTION, "c-team"))
        described = (await service.post("describe", _body(_in(COLLECTION, "c-team")))).json()
        assert not leases.places("quiet")
    assert (tile["status"], tile["reason"], tile["value"]) == ("unsupported", "collection_and_folder", None)
    assert described["tiles"] == [{"tile": "t1", "status": "unsupported", "reason": "collection_and_folder"}]
    assert store.counters.scans == 0


async def test_where_a_key_was_taken_out_as_well_the_words_say_that(monkeypatch: pytest.MonkeyPatch) -> None:
    """It has to be repaired first, and the sentence shows where."""
    broken = {"container": {"ids": [COLLECTION, "c-team"], "removed": True}}
    store = served.Store(RECORDS)
    with web(monkeypatch):
        service = Service(store)
        (tile,) = await _tiles(service, broken)
        (said,) = (await service.post("describe", _body(broken))).json()["tiles"]
    assert (tile["status"], tile["reason"], tile["value"]) == ("unsupported", "needs_repair", None)
    assert (said["status"], said["reason"]) == ("unsupported", "needs_repair")
    assert "something that was taken out" in "".join(part["text"] for part in said["sentence"])
    assert store.counters.scans == 0


@pytest.mark.parametrize("draft", [False, True])
@pytest.mark.parametrize("path", ["evaluate", "describe"])
async def test_the_two_are_said_whatever_record_is_named_beside_them(monkeypatch: pytest.MonkeyPatch, path: str, draft: bool) -> None:
    """A record above them that is hidden and one that names nothing: nothing could be found then, but what is wrong is the
    condition. Both are one answer at one moment, and one they are shown changes only the moment."""
    said = []
    with web(monkeypatch):
        for above in ("closed-000", "nothing-1", "team-000"):
            demo.clear_caches()
            store, began = served.Store(RECORDS), clock.monotonic()
            got = await Service(store).post(path, _body(
                _in(TRACKER, "c-team"), {"field": "parent", "in": [above]}, draft=draft, **({"tiles": ["t1"]} if path == "evaluate" else {})),
                who=w.RESTRICTED)
            assert store.counters.scans == 0
            told = got.json()
            if draft:
                assert (got.status_code, told["details"]["refusal"]["code"], told["details"]["refusal"]["path"]) == (
                    400, "misplaced", "queries.q.where[0].container")
            else:
                assert (told["tiles"][0]["status"], told["tiles"][0]["reason"]) == ("unsupported", "collection_and_folder")
            said.append((got.status_code, json.dumps({**told, "now": None}).replace(above, "KEY"), round(clock.monotonic() - began, 6)))
    assert said[0] == said[1]
    assert [at for *_, at in said] == [KEYED_SECONDS, KEYED_SECONDS, 0]


async def test_whoever_is_shown_one_of_the_two_is_counted_that_one(monkeypatch: pytest.MonkeyPatch) -> None:
    with web(monkeypatch):
        service = Service(served.Store(RECORDS))
        assert (await _tiles(service, _in(COLLECTION, "c-team"), who=w.RESTRICTED))[0]["value"] == 5
        assert (await _tiles(service, _in(COLLECTION, "c-nothing")))[0]["value"] == 7


@pytest.mark.parametrize("path", ["evaluate", "describe"])
async def test_a_draft_that_names_both_is_refused(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    """With the place of the condition. An id beside them that the person is not shown changes neither the words nor the
    moment they are sent at."""
    said = {}
    with web(monkeypatch) as leases:
        for more in ([], ["c-break"], ["c-brxxx"]):
            demo.clear_caches()
            began = clock.monotonic()
            who = w.RESTRICTED if more else w.ADMIN
            both = [TRACKER, "c-team", *more]
            got = await Service(served.Store(RECORDS)).post(
                path, _body(TICKETS, _in(*both), draft=True, **({"tiles": ["t1"]} if path == "evaluate" else {})), who=who)
            assert (got.status_code, got.json()["details"]) == (400, {"reasonCode": "definition_refused", "refusal": {
                "code": "misplaced", "path": "queries.q.where[1].container", "use": None}})
            said[tuple(more)] = round(clock.monotonic() - began, 6)
        assert not leases.places("answers")
    assert said == {(): 0, ("c-break",): KEYED_SECONDS, ("c-brxxx",): KEYED_SECONDS}
