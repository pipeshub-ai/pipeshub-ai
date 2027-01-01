"""Every record a fact of which is in a report is one of its sources, over generated worlds. A failure names the world's
seed: ``DASHBOARD_SEED=<it> DASHBOARD_WORLDS=1`` repeats it alone."""

from __future__ import annotations

import json
import math
import os
import random
from typing import TYPE_CHECKING, Any

import pytest

from app.modules.dashboards.contract import DefinitionRefused, read_stored
from app.modules.dashboards.report import read_report
from app.services.artifact_registry.models import Actor
from app.services.artifact_registry.source_access import withheld_versions
from app.utils import clock
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.at_random import (
    FIVE,
    _key,
    _tile,
    dashboard,
    five_people,
)
from tests.unit.modules.dashboards.reports import (
    ARTIFACTS,
    RECORDS,
    Place,
    naming_no_record,
)
from tests.unit.modules.dashboards.test_tiles_against_reference import (
    said_by_a_dashboard,
)
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from app.modules.dashboards.contract import Definition

WORLDS = int(os.environ.get("DASHBOARD_WORLDS", "200"))
SEED = int(os.environ.get("DASHBOARD_SEED", "9100"))
BATCHES = 4


def seeds(batch: int, worlds: int) -> range:
    """The first is ``SEED`` itself, so that the one a failure names is the one that is made again."""
    return range(SEED + batch, SEED + worlds, BATCHES)


def test_one_world_is_the_one_that_was_named() -> None:
    assert [seed for batch in range(BATCHES) for seed in seeds(batch, 1)] == [SEED]


def named_in(case: t.Case, content: dict[str, Any]) -> set[str]:
    """The records and containers the sentence names, by the reference's own reading of the condition."""
    said = {word["text"] for word in content["tiles"][0].get("sentence", ()) if word["kind"] in ("parent", "container")}
    keys = {i for c in t.conditions(case.tile.where) if c.get("field") in ("parent", "container") for i in c.get("in", ())}
    names = {r.id: r.name for r in case.records} | {c: f"Container {c}" for c in w.CONTAINERS}
    return {i for i in keys if names.get(i) in said}


def _texts(part: Any) -> Iterator[str]:  # noqa: ANN401 - any part of a JSON document
    if isinstance(part, str):
        yield part
    elif isinstance(part, dict | list):
        for inner in part.values() if isinstance(part, dict) else part:
            yield from _texts(inner)


@pytest.mark.timeout(1800)
@pytest.mark.parametrize("batch", range(BATCHES))
async def test_the_sources_are_the_records_that_are_shown(monkeypatch: pytest.MonkeyPatch, batch: int) -> None:
    wrong: list[Any] = []
    shared = 0
    with served.serving(monkeypatch), clock.use_clock(int(w.NOW.timestamp() * 1000)):
        for case, definition in said_by_a_dashboard(SEED + batch, len(seeds(batch, WORLDS)), BATCHES):
            for request in case.requests:
                place = Place(case.records)
                report = await place.make(definition, request)
                content, sources = await place.content(report), place.sources(report)
                tile = content["tiles"][0]
                want = {r.id for r in t.count(case.records, case.tile, request).matched} | named_in(case, content)
                if tile["status"] == "ok" and sources != want:
                    wrong.append((case.seed, request, "sources", sorted(sources ^ want)))
                told = set(_texts(content))
                if missing := [r.id for r in case.records if told & {r.id, r.name, f"/record/{r.id}"} and r.id not in sources]:
                    wrong.append((case.seed, request, "shown, no source", missing))
                empty = tile["status"] != "ok" or not tile["total"] or any(
                    c.get("field") == "parent" and "missing" in c for c in t.conditions(case.tile.where))
                known = place.made_from(report).source_record_ids is not None
                if known is empty or known is bool(report.only_for_maker) or known is bool(content["onlyForMaker"]):
                    wrong.append((case.seed, request, "known", known, tile))
                if known:
                    shared += 1
                    # The records that are no source could be anything: without them the report is the same.
                    alone = Place([r for r in case.records if r.id in sources])
                    again = await alone.content(await alone.make(definition, request))
                    if again != content:
                        wrong.append((case.seed, request, "says more than its sources", content, again))
    assert not wrong, f"{len(wrong)} wrong; the first: {wrong[0]}"
    assert WORLDS < 100 or shared > WORLDS // BATCHES // 2, "too few of these reports could be shared for the comparison to mean anything"


def drawn(rng: random.Random, records: list[w.Record], *, people: bool = False) -> Definition:
    """One or two queries that mostly find something, and up to four tiles; ``people``: with two more tiles that tell of some."""
    while True:
        queries: dict[str, Any] = {}
        tiles: list[dict[str, Any]] = []
        for name in ("a", "b")[:rng.choice((1, 1, 2))]:
            where = [{"field": "record_type", "in": ["TICKET"]}] if rng.random() < 0.8 else []
            if rng.random() < 0.6:
                where.append(w.random_tree(rng, 2, w.WORK_ATOMS))
            where += [_key(rng, records) for _ in range(rng.choice((0, 1, 1, 2)))]
            if rng.random() < 0.2:
                where.append({"person": {"role": "assignee", "ids": ["me"]}})
            queries[name] = where or [{"field": "record_type", "in": ["TICKET", "FILE"]}]
            tiles += [_tile(rng, name) for _ in range(rng.choice((1, 2)))]
        if people:
            queries["somebody"] = [{"person": {"role": "assignee", "ids": [rng.choice(sorted(w.EMAILS))]}}]
            tiles += [{"type": kind, "title": "A tile", "width": "half", "query": "somebody", **more} for kind, more in (
                ("number", {}), ("bar", {"group_by": {"person_role": rng.choice(("assignee", "reporter", "involved"))}}))]
        try:
            return served.definition(tiles, queries)
        except DefinitionRefused:      # a draw a dashboard cannot say
            continue


@pytest.mark.timeout(2400)
@pytest.mark.parametrize("batch", range(BATCHES))
async def test_a_reader_learns_nothing_of_what_they_cannot_open(monkeypatch: pytest.MonkeyPatch, batch: int) -> None:
    """No reference here: a report is given to whoever can open its sources, and made again in the world without what that
    reader can't open it is the same. Every record has words of its own, and some have no name."""
    five_people(monkeypatch)
    monkeypatch.setattr(w, "ASKERS", FIVE)
    wrong: list[Any] = []
    given_to = 0
    with served.serving(monkeypatch), clock.use_clock(int(w.NOW.timestamp() * 1000)):
        for seed in seeds(batch, math.ceil(WORLDS / 3)):
            rng = random.Random(seed)
            records = w.generate_work(seed, 24)
            for r in records:
                r.name = "" if rng.random() < 0.2 else f"title of {r.id}"
                if r.kind == "TICKET" and rng.random() < 0.3:
                    r.labels = (*r.labels, f"label of {r.id}")
            definition, by_id = drawn(rng, records), {r.id: r for r in records}
            for maker in FIVE:
                place, request = Place(records), t.Request(maker, demo_on=rng.random() < 0.5)
                report = await place.make(definition, request)
                content, sources = await place.content(report), place.sources(report)
                for reader in FIVE:
                    closed = await withheld_versions(place.graph, Actor(org_id=w.ORG, user_id=reader), [report.artifact_id])
                    given = 1 not in closed.get(report.artifact_id, ())
                    if reader == maker:
                        # It could be made, so its maker can open what is in it.
                        continue
                    opens = all(w.readable(by_id[s], reader) if s in by_id else opens_place(s, reader) for s in sources)
                    if given is not (opens and not report.only_for_maker):
                        wrong.append((seed, maker, reader, "given", given, sorted(sources)))
                    if not given:
                        continue
                    given_to += 1
                    without = Place(w.without_unreadable(records, reader))
                    again = await without.content(await without.make(definition, request))
                    if again != content:
                        wrong.append((seed, maker, reader, "learns", content, again))
    assert not wrong, f"{len(wrong)} wrong; the first: {wrong[0]}"
    assert WORLDS < 100 or given_to, "nobody was given a report"


@pytest.mark.timeout(2400)
@pytest.mark.parametrize("batch", range(BATCHES))
async def test_every_tile_names_the_records_it_counted(
    monkeypatch: pytest.MonkeyPatch, record_property: Callable[[str, object], None], batch: int,
) -> None:
    """Whole dashboards, of up to twelve tiles: a tile that shows a number has named every record behind it, so none of these
    reports is closed for that. With one run that names none, each tile it serves is a cause, and no other is a new one."""
    wrong: list[Any] = []
    counted = silenced = 0
    with served.serving(monkeypatch), clock.use_clock(int(w.NOW.timestamp() * 1000)):
        for seed in seeds(batch, WORLDS):
            rng = random.Random(seed)
            records = w.generate_work(seed, 24)
            definition, request = read_stored(dashboard(rng, records)), t.Request(rng.choice(w.ASKERS), demo_on=rng.random() < 0.5)
            place = Place(records)
            with naming_no_record([]) as ended:
                report = await place.make(definition, request)
            shown = {tile["tile"]: tile for tile in (await place.content(report))["tiles"]}
            numbers = [ref for ref, tile in shown.items() if tile["status"] == "ok" and tile["type"] != "text" and tile.get("total")]
            counted += len(numbers)
            named = {ref: outcome.result and len(outcome.result.matched_ids) for run, outcome in ended for ref in run.tiles}
            if missing := [ref for ref in numbers if named[ref] != shown[ref]["total"]]:
                wrong.append((seed, request, "names fewer than it counted", missing))
            if any(cause["reason"] == "sources_unknown" for cause in report.only_for_maker):
                wrong.append((seed, request, "closed", report.only_for_maker))
            serving = [run for run, _ in ended if not {*numbers}.isdisjoint(run.tiles)]
            if not serving:
                continue
            silent, other = rng.choice(serving), Place(records)
            with naming_no_record(silent.tiles):
                closed = await other.make(definition, request)
            want = {ref for ref in numbers if ref in silent.tiles}
            silenced += len(want)
            causes = {cause["tile"] for cause in closed.only_for_maker if cause["reason"] == "sources_unknown"}
            if causes != want or other.made_from(closed).source_record_ids is not None:
                wrong.append((seed, request, "one run named none", causes, want))
    record_property("worlds and tiles", f"{len(seeds(batch, WORLDS))} worlds, {counted} tiles with a number, {silenced} silenced")
    assert not wrong, f"{len(wrong)} wrong; the first: {wrong[0]}"
    assert WORLDS < 100 or min(counted, silenced) > WORLDS // BATCHES // 2, "too few of these tiles show a number"


class Called(served.Store):
    """The world with every person called ``mark``: on the records and in the directory, by name and by address."""

    def __init__(self, records: list[w.Record], mark: str) -> None:
        super().__init__(records)
        self.mark = mark

    def _call(self, person: dict[str, Any]) -> dict[str, Any]:
        # The address still tells which accounts are one person.
        return {**person, "name": f"{self.mark} {person['id']}", "email": f"{self.mark}.{person['email'].casefold()}"}

    async def get_person_nodes(self, *args: Any, **more: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return [self._call(n) for n in await super().get_person_nodes(*args, **more)]

    async def get_record_query_rows(self, *args: Any, **more: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return [{**row, "people": [self._call(p) for p in row.get("people") or ()]}
                for row in await super().get_record_query_rows(*args, **more)]


def _people_in(content: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    for tile in content["tiles"]:
        out |= {word["id"] for word in tile.get("sentence", ()) if word["kind"] == "person"}
        if "person_role" in tile.get("group_by", {}):
            assert all(set(bar) == {"key", "count"} for bar in tile.get("groups", ())), tile
            out |= {bar["key"] for bar in tile.get("groups", ())}
    return out


@pytest.mark.timeout(1800)
@pytest.mark.parametrize("batch", range(BATCHES))
async def test_nobody_s_name_or_address_is_stored(monkeypatch: pytest.MonkeyPatch, batch: int) -> None:
    """Somebody who leaves, or is called something else, leaves nothing in the reports there are. So a report is the same bytes
    whatever people are called, the maker included; what of them is in it is an id, and all ids are listed."""
    five_people(monkeypatch)
    monkeypatch.setattr(w, "ASKERS", FIVE)
    wrong: list[Any] = []
    told = 0
    with served.serving(monkeypatch), clock.use_clock(int(w.NOW.timestamp() * 1000)):
        for seed in seeds(batch, WORLDS):
            rng = random.Random(seed)
            records = w.generate_work(seed, 24)
            definition, request = drawn(rng, records, people=True), t.Request(rng.choice(FIVE[:4]), demo_on=rng.random() < 0.5)
            kept = []
            for mark in ("zzmarkone", "aamarktwo"):
                place = Place([], Called(records, mark))
                place.graph.users[request.asker] |= {"fullName": f"{mark} maker", "email": f"{mark}@org.test"}
                stored = await place.stored(report := await place.make(definition, request))
                nodes = json.dumps([place.graph.nodes[kind][report.artifact_id] for kind in (RECORDS, ARTIFACTS)], default=str)
                if mark in stored.decode() or mark in nodes:
                    wrong.append((seed, request, "a name", stored.decode()))
                kept.append(stored)
            content = read_report(kept[0])
            if kept[0] != kept[1]:
                wrong.append((seed, request, "says how they are called", *kept))
            if content["people"] != sorted(_people_in(content)):
                wrong.append((seed, request, "listed", content["people"], _people_in(content)))
            told += bool(content["people"])
    assert not wrong, f"{len(wrong)} wrong; the first: {wrong[0]}"
    assert WORLDS < 100 or told > WORLDS // BATCHES // 4, "too few of these reports tell of anybody"


def opens_place(place: str, reader: str) -> bool:
    return w.reaches_container(place, reader) if place in w.CONTAINERS else place in {w.RECORD_LEVEL_APP, *w.APP_GRANTS[reader]}
