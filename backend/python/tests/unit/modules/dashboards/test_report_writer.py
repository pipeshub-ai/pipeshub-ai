"""What a report keeps, whom it is for and why, and that nothing is left behind when none is made."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.dashboards import availability, evaluator
from app.modules.dashboards import report as writer
from app.modules.dashboards.contract import read_stored
from app.modules.dashboards.limits import LimitsUnavailable, OverLimit
from app.modules.dashboards.plan import QueryRun
from app.modules.dashboards.report import RecordsChanged, ReportsOff, TooManySources
from app.modules.dashboards.result import RunOutcome
from app.modules.dashboards.source import RecordsRead, RecordsSource, _Noting
from app.modules.retrieval.record_query.model import RecordQueryResult
from app.services.artifact_registry import versioning
from app.services.artifact_registry.erasure import ArtifactEraser
from app.services.artifact_registry.versioning import VersionSyncError
from tests.support.log_capture import assert_text_free
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.reports import (
    ARTIFACTS,
    RECORDS,
    TILE,
    Place,
    naming_no_record,
)
from tests.unit.modules.dashboards.worlds import TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

if TYPE_CHECKING:
    from collections.abc import Iterable

ME = t.Request(w.ADMIN)
NUMBER = {**TILE, "type": "number"}
TABLE = {**TILE, "type": "table", "columns": ["title", "labels"], "sort": "newest", "rows": 5}
BAR = {**TILE, "type": "bar", "group_by": {"field": "labels"}}
TEXT = {"type": "text", "title": "Note", "width": "full", "text": "Read this first"}
NONE = {"none": (TICKETS, {"field": "labels", "in": ["no such label"]})}


def _of(*tiles: dict[str, Any], **queries: Any) -> Any:  # noqa: ANN401
    asked = {tile["query"] for tile in tiles if "query" in tile}
    known = {"q": (TICKETS,), **queries}
    return served.definition(list(tiles), {name: known[name] for name in sorted(asked)}, title="How we stand")


async def test_a_report_holds_what_the_page_shows_and_needs_nothing_else(monkeypatch: pytest.MonkeyPatch) -> None:
    records = tickets("a", 3, labels=("red",))
    place = Place(records)
    with served.serving(monkeypatch):
        report = await place.make(_of(NUMBER, TABLE, BAR, TEXT), ME)
        content = await place.content(report)
    number, table, bar, text = content["tiles"]
    assert (content["schemaVersion"], content["definitionVersion"], content["title"], content["layout"], content["onlyForMaker"]) == (1, 1, "How we stand", "grid", [])
    assert (number["value"], number["status"], number["title"], number["width"]) == (3, "ok", "Open work", "half")
    assert {r["id"] for r in table["rows"]} == {r.id for r in records} and table["columns"] == ["title", "labels"]
    assert [(g["label"], g["count"]) for g in bar["groups"]] == [("red", 3)]
    assert text == {"tile": "t4", "type": "text", "status": "ok", "reason": None, "title": "Note", "width": "full",
                    "text": "Read this first"}
    assert "".join(word["text"] for word in number["sentence"]).startswith("The number of records where")
    assert report.only_for_maker == ()
    made_from = place.made_from(report)
    assert made_from.source_record_ids == sorted(r.id for r in records)
    assert made_from.made_for_another      # what holds the maker to every source, and to no publication of one
    doc = place.graph.nodes[ARTIFACTS][report.artifact_id]
    assert (doc["artifactType"], doc["conversationId"], doc["description"]) == ("DASHBOARD_SNAPSHOT", None, "")
    # Storage takes no type it does not know; what the report is stands on its record.
    record = place.graph.nodes[RECORDS][report.artifact_id]
    assert record["mimeType"] == "application/vnd.pipeshub.dashboard-snapshot+json"
    file = place.blobs.documents[record["externalRecordId"]]
    assert (file["content_type"], file["folder"]) == ("application/json", "dashboards/reports/files")


async def test_the_name_tells_when_and_nothing_else(monkeypatch: pytest.MonkeyPatch) -> None:
    place = Place(tickets("a", 1))
    with served.serving(monkeypatch):
        report = await place.make(_of(NUMBER), ME)
    stored = {name: nodes for name, nodes in place.graph.nodes.items() if name in (RECORDS, ARTIFACTS)}
    assert place.graph.nodes[RECORDS][report.artifact_id]["recordName"] == f"Report {w.NOW:%Y-%m-%d %H.%M}.json"
    assert "How we stand" not in json.dumps(stored, default=str)


@pytest.mark.parametrize(("tiles", "queries", "why"), [
    ([NUMBER, {**NUMBER, "query": "none"}], NONE, [("t2", "zero")]),
    ([{**TABLE, "query": "none"}, NUMBER], NONE, [("t1", "zero")]),
    ([{**BAR, "query": "none"}, NUMBER], NONE, [("t1", "zero")]),
    ([{**NUMBER, "query": "none", "measure": {"op": "avg", "field": "points"}}, NUMBER], NONE, [("t1", "zero")]),
    ([NUMBER, {**NUMBER, "query": "k"}], {"k": ({"field": "container", "in": ["c-nowhere"]},)}, [("t2", "nothing_visible")]),
])
async def test_what_no_record_stands_for_is_the_maker_s_alone(
    monkeypatch: pytest.MonkeyPatch, tiles: list[Any], queries: dict[str, Any], why: list[Any],
) -> None:
    place = Place(tickets("a", 2))
    with served.serving(monkeypatch):
        report = await place.make(_of(*tiles, **queries), ME)
        content = await place.content(report)
    assert [(x["tile"], x["reason"]) for x in report.only_for_maker] == why
    assert content["onlyForMaker"] == list(report.only_for_maker)
    assert place.made_from(report).source_record_ids is None
    # The ids are kept all the same, for a deletion to find.
    assert place.sources(report) == {r.id for r in tickets("a", 2)}


@pytest.mark.parametrize("ends", ["first", "last"])
@pytest.mark.parametrize("query", ["q", "other"], ids=["of one query", "of two"])
async def test_a_number_that_names_no_record_is_the_maker_s_alone_whenever_it_ends(
    monkeypatch: pytest.MonkeyPatch, query: str, ends: str,
) -> None:
    """The records of the tile beside it do not stand for it."""
    place = Place(tickets("a", 2, labels=("red",)))
    other = (TICKETS, {"field": "labels", "in": ["red"]})
    with served.serving(monkeypatch), naming_no_record(["t2"], ends=ends) as ended:
        report = await place.make(_of(BAR, {**BAR, "query": query, "group_by": {"field": "status"}}, other=other), ME)
        content = await place.content(report)
    assert [run.tiles for run, _ in ended] == ([("t2",), ("t1",)] if ends == "first" else [("t1",), ("t2",)])
    assert [(t["status"], t["value"]) for t in content["tiles"]] == [("ok", 2), ("ok", 2)]
    assert report.only_for_maker == ({"tile": "t2", "reason": "sources_unknown"},)
    assert content["onlyForMaker"] == list(report.only_for_maker)
    made_from = place.made_from(report)
    # The ids there are stay with the report, for a deletion to find.
    assert made_from.source_record_ids is None and place.sources(report) == {r.id for r in tickets("a", 2)}


@pytest.mark.parametrize("named", [0, 1, 2], ids=["none", "one", "all but one"])
async def test_a_report_of_one_number_that_does_not_name_all_its_records_says_so(monkeypatch: pytest.MonkeyPatch, named: int) -> None:
    """Somebody who can open the records it names would read a number made of others too."""
    place = Place(tickets("a", 3))
    with served.serving(monkeypatch), naming_no_record(["t1"], but=named):
        report = await place.make(_of(NUMBER), ME)
    assert report.only_for_maker == ({"tile": "t1", "reason": "sources_unknown"},)
    assert place.made_from(report).source_record_ids is None


async def test_one_such_number_among_others_is_the_only_cause(monkeypatch: pytest.MonkeyPatch) -> None:
    """A zero keeps its own reason, and a text has no number that could come from anywhere."""
    place = Place(tickets("a", 2, labels=("red",)))
    other = (TICKETS, {"field": "labels", "in": ["red"]})
    with served.serving(monkeypatch), naming_no_record(["t2", "t4"]):
        report = await place.make(_of(NUMBER, {**NUMBER, "query": "other"}, TEXT, {**NUMBER, "query": "none"}, other=other, **NONE), ME)
    assert report.only_for_maker == ({"tile": "t2", "reason": "sources_unknown"}, {"tile": "t4", "reason": "zero"})


@pytest.mark.parametrize(("runs", "known"), [
    ([(2, "ab")], True), ([(2, "a")], False), ([(2, "")], False), ([(0, "")], False),
    ([(2, "ab"), (2, "ab")], True), ([(2, "ab"), (2, "b")], False), ([(2, "b"), (2, "ab")], False), ([(2, "ab"), (2, "")], False), ([(2, "ab"), (0, "")], False),
    ([(2, ""), (2, "ab")], False),
])
async def test_a_tile_is_known_only_if_every_run_of_it_named_all_it_counted(runs: list[tuple[int, str]], *, known: bool) -> None:
    class Counts:
        async def run(self, *_: object) -> RunOutcome:
            total, named = left.pop(0)
            return RunOutcome("finished", RecordQueryResult(total=total, matched_ids=frozenset(named)))

    left, read = [*runs], RecordsRead()
    for _ in runs:
        await _Noting(Counts(), read).run(None, QueryRun("q", ("t1",)), 0.0)  # type: ignore[arg-type]
    assert read.says_of("t1") is known
    # What was named stays, for a deletion to find.
    assert read.ids == set("".join(named for _, named in runs))


async def test_a_source_that_notes_nothing_is_never_taken_as_known(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RecordsRead, "source", lambda _self, definition, anchor: RecordsSource(definition, anchor))
    place = Place(tickets("a", 2))
    inside = tickets("a", 1)[0].container
    with served.serving(monkeypatch):
        # The container its sentence names is a source, so the report has one.
        report = await place.make(_of({**NUMBER, "query": "k"}, k=(TICKETS, {"field": "container", "in": [inside]})), ME)
    assert place.sources(report) == {inside}
    assert report.only_for_maker == ({"tile": "t1", "reason": "sources_unknown"},)


@pytest.mark.parametrize("missing", [False, True], ids=["has one", "has none"])
async def test_what_is_said_of_a_parent_nobody_names_is_the_maker_s_alone(monkeypatch: pytest.MonkeyPatch, *, missing: bool) -> None:
    """A ticket below another: "it has a parent you can open" is about the other one, which is not in the report. Somebody who
    can open the first alone would learn that there is a second."""
    (above,) = tickets("above", 1, labels=("red",))
    (below,) = tickets("below", 1, labels=("red",), parent=above.id)
    place = Place([above, below])
    asked = ({"field": "labels", "in": ["red"]}, {"field": "parent", "missing": missing})
    with served.serving(monkeypatch):
        report = await place.make(_of({**NUMBER, "query": "k"}, NUMBER, k=asked), ME)
        content = await place.content(report)
    assert [t["value"] for t in content["tiles"]] == [1, 2]
    assert [(x["tile"], x["reason"]) for x in report.only_for_maker] == [("t1", "parents_not_named")]
    assert place.made_from(report).source_record_ids is None


async def test_a_tile_that_failed_or_is_not_known_is_the_maker_s_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    broken = Place([], served.Store(tickets("a", 2), fail="scan"))
    data = _of(NUMBER, NUMBER).data
    newer = read_stored({**data, "tiles": [data["tiles"][0], {**data["tiles"][1], "type": "map"}]})
    known = Place(tickets("a", 2))
    with served.serving(monkeypatch):
        failed = await broken.make(_of(NUMBER), ME)
        unknown = await known.make(newer, ME)
        content = await known.content(unknown)
    assert [x["reason"] for x in failed.only_for_maker] == ["unavailable"]
    assert [(x["tile"], x["reason"]) for x in unknown.only_for_maker] == [("t2", "newer_version")]
    assert content["tiles"][1] == {"tile": "t2", "type": None, "status": "unsupported", "reason": "newer_version"}


async def test_what_is_said_of_records_that_were_not_counted_is_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """The page says how many records lack a field; those records are no source of the numbers."""
    records = [*tickets("a", 2, labels=("red",)), *tickets("b", 4, labels=())]
    red = (TICKETS, {"field": "labels", "in": ["red"]})
    place = Place(records)
    with served.serving(monkeypatch):
        definition = _of({**NUMBER, "query": "red"}, red=red)
        page = await served.ask(place.store, writer.Asked(definition, ("t1",)), ME)
        content = await place.content(report := await place.make(definition, ME))
    assert page["tiles"][0]["lacking"] == {"labels": 4} and page["sources"]
    assert "lacking" not in content["tiles"][0] and "sources" not in content
    assert place.sources(report) == {r.id for r in records[:2]}


async def test_a_container_that_is_named_is_a_source_and_one_that_is_not_shown_is_not(monkeypatch: pytest.MonkeyPatch) -> None:
    place = Place(tickets("a", 2))
    inside = tickets("a", 1)[0].container
    with served.serving(monkeypatch):
        report = await place.make(_of({**NUMBER, "query": "k"}, k=({"field": "container", "in": [inside, "c-nowhere"]},)), ME)
        content = await place.content(report)
    said = {word["text"] for word in content["tiles"][0]["sentence"]}
    assert f"Container {inside}" in said and "something that is not counted here" in said
    assert "c-nowhere" not in json.dumps(content)
    assert place.sources(report) == {inside, *(r.id for r in tickets("a", 2))}


async def test_a_part_that_was_taken_out_is_not_counted_and_makes_the_report_the_maker_s_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    place = Place(tickets("a", 2))
    with served.serving(monkeypatch):
        report = await place.make(_of(NUMBER, {**NUMBER, "query": "k"}, k=(TICKETS, {"person": {"role": "assignee", "removed": True}})), ME)
        whole, broken = (await place.content(report))["tiles"]
        opened = (await place.open(report, ME.asker))["tiles"][1]
    assert (whole["status"], whole["value"]) == ("ok", 2)
    for tile in (broken, opened):
        assert (tile["status"], tile["reason"], tile.get("value")) == ("unsupported", "needs_repair", None)
        assert "something that was taken out" in "".join(word["text"] for word in tile["sentence"])
    assert [(x["tile"], x["reason"]) for x in report.only_for_maker] == [("t2", "needs_repair")]


async def test_a_report_somebody_makes_of_a_dashboard_they_were_given_holds_nothing_they_cannot_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its author named a place and a person this maker is not shown."""
    place = Place(tickets("a", 2))
    asked = _of(NUMBER, {**NUMBER, "query": "k"}, k=(
        TICKETS, {"field": "container", "in": ["c-closed"]}, {"person": {"role": "assignee", "ids": ["u-hidden"]}}))
    with served.serving(monkeypatch):
        report = await place.make(asked, ME)
        kept, opened = (await place.stored(report)).decode(), json.dumps(await place.open(report, ME.asker))
    for said in (kept, opened):
        assert "c-closed" not in said and "u-hidden" not in said
    assert [(x["tile"], x["reason"]) for x in report.only_for_maker] == [("t2", "nothing_visible")]


NAMELESS = ["", " ", "\u200b", "\u202e", "Above"]


@pytest.mark.parametrize("name", NAMELESS, ids=["empty", "blank", "zero width", "direction mark", "a name"])
@pytest.mark.parametrize("kind", ["parent", "container"])
async def test_what_is_told_of_is_a_source_whatever_it_is_called(monkeypatch: pytest.MonkeyPatch, kind: str, name: str) -> None:
    """"It is directly under something without a name" still says that there is one."""
    (above,) = tickets("above", 1)
    above.name = name
    store = served.Store([above, *tickets("below", 2, parent=above.id)])
    real = store.get_nodes_by_field_in

    async def renamed(collection: str, *args: Any, **more: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return [{**d, "groupName": name} if "groupName" in d else d for d in await real(collection, *args, **more)]

    monkeypatch.setattr(store, "get_nodes_by_field_in", renamed)
    place, key = Place([], store), above.id if kind == "parent" else "c-team"
    with served.serving(monkeypatch):
        report = await place.make(_of({**NUMBER, "query": "k"}, k=(TICKETS, {"field": kind, "in": [key]})), ME)
        content = await place.content(report)
    told = "".join(word["text"] for word in content["tiles"][0]["sentence"])
    assert (name if name == "Above" else "something without a name") in told
    assert key in place.sources(report)
    assert report.only_for_maker == ()


MAKER, SOMEBODY = {"kind": "maker"}, {"text": "a person", "kind": "plain"}


@pytest.mark.parametrize(("where", "before", "after"), [
    ((TICKETS, {"person": {"role": "assignee", "ids": ["me"]}}), "assignee is ", None),
    ((), "every record ", " can open"),
    ((TICKETS, {"field": "parent", "missing": True}), "it has no parent ", " can open"),
])
async def test_a_sentence_says_that_it_was_counted_for_the_maker(
    monkeypatch: pytest.MonkeyPatch, where: Any, before: str, after: str | None,  # noqa: ANN401
) -> None:
    """Somebody else reads it: "assignee is you" would be about them. Who the maker is, the registry knows."""
    place = Place(tickets("a", 2, people=[w.person_on(w.ASSIGNEE, w.ADMIN)]))
    with served.serving(monkeypatch):
        content = await place.content(await place.make(_of({**NUMBER, "query": "k"}, k=where), ME))
    (tile,) = content["tiles"]
    at = tile["sentence"].index(MAKER)
    said = [word.get("text", "") for word in tile["sentence"]]
    assert tile["value"] == 2
    assert "".join(said[:at]).endswith(before) and said[at + 1:] == ([after] if after else [])
    assert "you" not in {part for text in said for part in text.split()}
    assert content["people"] == []


async def test_a_person_is_told_of_only_if_a_counted_record_holds_them(monkeypatch: pytest.MonkeyPatch) -> None:
    """One person with two accounts; the other account is on a ticket that was not counted."""
    counted = tickets("counted", 2, people=[w.person_on(w.ASSIGNEE, "u-restricted-2")])
    other = tickets("other", 1, direct=frozenset({w.ADMIN}), people=[w.person_on(w.REPORTER, w.RESTRICTED)])
    where = (TICKETS, {"person": {"role": "assignee", "ids": ["u-restricted-2"]}})
    said = []
    for records in ([*counted, *other], counted):
        place = Place(records)
        with monkeypatch.context() as patched, served.serving(patched):
            said.append(await place.content(await place.make(_of({**NUMBER, "query": "k"}, k=where), ME)))
    assert said[0] == said[1]
    assert {"kind": "person", "id": w.RESTRICTED} in said[0]["tiles"][0]["sentence"]
    assert said[0]["people"] == [w.RESTRICTED]


async def test_one_of_two_people_is_not_told(monkeypatch: pytest.MonkeyPatch) -> None:
    place = Place([*tickets("a", 2, people=[w.person_on(w.ASSIGNEE, w.ADMIN)]),
                   *tickets("b", 1, people=[w.person_on(w.REPORTER, w.COLLEAGUE)])])
    where = (TICKETS, {"person": {"role": "assignee", "ids": [w.ADMIN, w.COLLEAGUE]}})
    with served.serving(monkeypatch):
        content = await place.content(await place.make(_of({**NUMBER, "query": "k"}, k=where), ME))
    assert content["tiles"][0]["value"] == 2
    assert w.COLLEAGUE not in json.dumps(content) and w.ADMIN not in json.dumps(content)
    assert content["people"] == []
    assert content["tiles"][0]["sentence"].count(SOMEBODY) == 2


async def test_a_person_told_of_in_one_tile_is_not_in_the_next_whose_query_rules_them_out(monkeypatch: pytest.MonkeyPatch) -> None:
    place = Place([*tickets("a", 2, people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)]), *tickets("b", 1)])
    them = {"person": {"role": "assignee", "ids": [w.COLLEAGUE]}}
    with served.serving(monkeypatch):
        content = await place.content(await place.make(
            _of({**NUMBER, "query": "a"}, {**NUMBER, "query": "b"}, a=(TICKETS, them), b=(TICKETS, {"not": them})), ME))
    first, second = content["tiles"]
    assert (first["value"], second["value"]) == (2, 1)
    assert {"kind": "person", "id": w.COLLEAGUE} in first["sentence"]
    assert w.COLLEAGUE not in json.dumps(second) and SOMEBODY in second["sentence"]
    assert content["people"] == [w.COLLEAGUE]


async def test_a_sum_says_what_was_summed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without it nobody can be told of which field some records had no number."""
    place = Place([*tickets("a", 2, points=3), *tickets("b", 1)])
    measure = {"op": "sum", "field": "points"}
    with served.serving(monkeypatch):
        (number,) = (await place.content(await place.make(_of({**NUMBER, "measure": measure}), ME)))["tiles"]
    assert (number["measure"], number["value"], number["total"], number["withoutNumber"]) == (measure, 6, 3, 1)


async def test_bars_of_people_hold_ids_and_say_that_they_do(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a label nothing else tells that a key is a person and not a value. A bar of values keeps its labels: they come
    from the records that were counted."""
    place = Place([*tickets("a", 2, labels=("red",), people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)]),
                   *tickets("b", 2, people=[w.person_on(w.ASSIGNEE, w.ADMIN)]),
                   *tickets("c", 1, people=[w.person_on(w.ASSIGNEE, w.NO_ACCESS)])])
    by_person = {"person_role": "assignee"}
    with served.serving(monkeypatch):
        content = await place.content(await place.make(
            _of({**BAR, "group_by": by_person}, BAR, {**TILE, "type": "line", "group_by": {"month": "due"}}), ME))
    people, labels, months = content["tiles"]
    assert people["group_by"] == by_person
    # As many each: in the order of the ids, which tells nothing of the names.
    assert people["groups"] == [{"key": w.ADMIN, "count": 2}, {"key": w.COLLEAGUE, "count": 2}, {"key": w.NO_ACCESS, "count": 1}]
    assert content["people"] == sorted([w.ADMIN, w.COLLEAGUE, w.NO_ACCESS])
    assert (labels["group_by"], months["group_by"]) == ({"field": "labels"}, {"month": "due"})
    assert labels["groups"] == [{"key": "red", "label": "red", "count": 2}]


class Joined(served.Store):
    """A colleague who was an outsider before they joined: two nodes of one address, and the tickets hold the first."""

    OUTSIDER, MEMBER = "1-outsider", "9-member"
    ON_TICKETS: ClassVar = {"role": w.ASSIGNEE, "id": OUTSIDER, "collection": CollectionNames.PEOPLE.value, "name": "Joiner", "email": "joiner@org.test"}

    def __init__(self) -> None:
        super().__init__(tickets("a", 2, people=[self.ON_TICKETS]))
        self.nodes = [{"id": self.OUTSIDER, "collection": CollectionNames.PEOPLE.value, "name": "Joiner", "email": "joiner@org.test"},
                      {"id": self.MEMBER, "collection": CollectionNames.USERS.value, "name": "Joiner", "email": "Joiner@org.test"}]

    async def get_person_nodes(self, org_id: str, ids: list[str], **more: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        mine = [n for n in self.nodes if {m["id"] for m in self.nodes} & {*ids}]
        return [*mine, *await super().get_person_nodes(org_id, ids, **more)]


async def test_of_a_colleague_the_id_of_the_member_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """When a member is erased only their own node goes. By the id of the outsider they once were, a report would still find
    their name."""
    store = Joined()
    place = Place([], store)
    mine = (TICKETS, {"person": {"role": "assignee", "ids": [Joined.OUTSIDER]}})
    with served.serving(monkeypatch):
        report = await place.make(_of({**NUMBER, "query": "mine"}, {**BAR, "group_by": {"person_role": "assignee"}}, mine=mine), ME)
        content = await place.content(report)
    number, bar = content["tiles"]
    assert {"kind": "person", "id": Joined.MEMBER} in number["sentence"]
    assert bar["groups"] == [{"key": Joined.MEMBER, "count": 2}]
    assert content["people"] == [Joined.MEMBER]
    assert Joined.OUTSIDER not in json.dumps(content)


async def test_without_the_directory_no_report_is_made(monkeypatch: pytest.MonkeyPatch) -> None:
    """Which id of a person to keep is not known then."""
    store = served.Store(tickets("a", 2, people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)]))
    place = Place([], store)

    async def down(*_: Any, **__: Any) -> Any:  # noqa: ANN401
        raise ConnectionError("graph down")

    monkeypatch.setattr(store, "get_person_nodes", down)
    with served.serving(monkeypatch), pytest.raises(ConnectionError):
        await place.make(_of({**BAR, "group_by": {"person_role": "assignee"}}), ME)
    _nothing_left(place)


STORED = Path(__file__).parent / "stored_reports"


async def test_a_stored_report_is_what_this_version_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reports that were stored are never written again. When this fails the format has changed: give it a new version, and leave
    the file of this one as it is."""
    place = Place(tickets("a", 3, labels=("red",), points=2, people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)]))
    mine = (TICKETS, {"person": {"role": "assignee", "ids": [w.COLLEAGUE]}}, {"field": "container", "in": ["c-team"]},
            {"not": {"person": {"role": "reporter", "ids": ["me"]}}})
    tiles = ({**NUMBER, "query": "mine"}, TABLE, BAR, {**BAR, "group_by": {"person_role": "assignee"}}, TEXT,
             {**NUMBER, "measure": {"op": "sum", "field": "points"}})
    with served.serving(monkeypatch):
        report = await place.make(_of(*tiles, mine=mine), ME)
    stored = await place.stored(report)
    kept = (STORED / "v1.json").read_bytes()
    assert writer.read_report(stored) == writer.read_report(kept)


@pytest.mark.parametrize("stored", [
    b"", b"[]", b"null", b"{}", b'{"schemaVersion": 2}', b'{"schemaVersion": 0}', b'{"schemaVersion": "1"}', b'{"schemaVersion": true}',
    b'{"schemaVersion": 1.0}', b"\xff\xfe", b'{"schemaVersion": 1'])
def test_a_report_of_an_unknown_version_is_refused(stored: bytes) -> None:
    with pytest.raises(writer.UnknownReport):
        writer.read_report(stored)


async def test_archived_records_are_not_told_of(monkeypatch: pytest.MonkeyPatch) -> None:
    store = served.Store([*tickets("live", 2), *tickets("old", 3)])
    real = store.get_record_query_rows

    async def rows(*args: Any, **more: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return [{**r, "contentState": "archived"} if r["_key"].startswith("old") else r for r in await real(*args, **more)]

    monkeypatch.setattr(store, "get_record_query_rows", rows)
    place = Place([], store)
    with served.serving(monkeypatch):
        page = await served.ask(store, writer.Asked(_of(NUMBER), ("t1",)), ME)
        report = await place.make(_of(NUMBER), ME)
        content = await place.content(report)
    assert (page["tiles"][0]["archivedNotCounted"], content["tiles"][0]["value"]) == (3, 2)
    assert "archived" not in json.dumps(content)
    assert place.sources(report) == {"live-000", "live-001"}


async def test_a_page_with_many_queries_is_counted_at_one_moment_and_within_the_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Four queries that name something by its key: two at a time, and who looks is read once for all of it."""
    place, made = Place(tickets("a", 2)), []
    real = served.viewer

    async def viewer(*args: Any) -> Any:  # noqa: ANN401
        made.append(1)
        return await real(*args)

    where = {f"k{n}": (TICKETS, {"field": "container", "in": ["c-team"]}, {"field": "status", "in": ["OPEN", *more]})
             for n, more in enumerate([[], ["DONE"], ["BLOCKED"], ["IN_PROGRESS"]])}
    with served.serving(monkeypatch):
        monkeypatch.setattr(served, "viewer", viewer)
        report = await place.make(_of(NUMBER, *({**NUMBER, "query": query} for query in where), **where), ME)
    assert report.only_for_maker == ()
    assert len(made) == 1


@pytest.mark.parametrize(("where", "named"), [
    (({"person": {"role": "assignee", "ids": [w.ADMIN]}},), True),
    (({"all_of": [TICKETS, {"person": {"role": "assignee", "ids": [w.ADMIN]}}]},), True),
    (({"any_of": [TICKETS, {"person": {"role": "assignee", "ids": [w.ADMIN]}}]},), False),
    ((TICKETS, {"not": {"person": {"role": "reporter", "ids": [w.ADMIN]}}}), False),
])
async def test_a_person_is_told_of_only_where_every_counted_record_holds_them(
    monkeypatch: pytest.MonkeyPatch, where: Any, named: bool,  # noqa: ANN401
) -> None:
    place = Place(tickets("a", 2, people=[w.person_on(w.ASSIGNEE, w.ADMIN)]))
    with served.serving(monkeypatch):
        content = await place.content(await place.make(_of({**NUMBER, "query": "k"}, k=where), ME))
    assert content["tiles"][0]["value"] == 2
    assert content["tiles"][0]["sentence"].count({"kind": "person", "id": w.ADMIN} if named else SOMEBODY) == 1
    assert content["people"] == ([w.ADMIN] if named else [])


@pytest.mark.parametrize("over", [False, True])
async def test_many_records_are_the_maker_s_alone_and_too_many_make_no_report(
    monkeypatch: pytest.MonkeyPatch, over: bool,
) -> None:
    monkeypatch.setattr(writer, "MAX_PROVENANCE_SOURCES", 4)
    monkeypatch.setattr(writer, "MOST_SOURCES", 4 if over else 5)
    place = Place(tickets("a", 5))
    with served.serving(monkeypatch):
        if over:
            with pytest.raises(TooManySources):
                await place.make(_of(NUMBER), ME)
            assert not place.graph.nodes[ARTIFACTS] and not place.blobs.documents
            return
        report = await place.make(_of(NUMBER), ME)
    assert [(x["tile"], x["reason"]) for x in report.only_for_maker] == [(None, "too_many_records")]
    assert len(place.sources(report)) == 5


async def test_while_dashboards_are_off_no_report_is_made_and_those_there_are_stay_open(monkeypatch: pytest.MonkeyPatch) -> None:
    place = Place(tickets("a", 2))
    with served.serving(monkeypatch):
        report = await place.make(_of(NUMBER), ME)
        with pytest.raises(ReportsOff):
            await place.make(_of(NUMBER), ME, ENABLE_DASHBOARDS=False)
        monkeypatch.setattr(availability, "DASHBOARDS_AVAILABLE", False)
        with pytest.raises(ReportsOff):
            await place.make(_of(NUMBER), ME)
    assert list(place.graph.nodes[ARTIFACTS]) == [report.artifact_id]
    assert await _opens(place, report.artifact_id)


async def _opens(place: Place, artifact_id: str) -> bool:
    from app.services.artifact_registry.access import (
        AccessPolicy,
        ArtifactNotFoundError,
    )
    from app.services.artifact_registry.models import Actor

    try:
        _ = await AccessPolicy(place.graph).authorize_version(Actor(org_id=w.ORG, user_id=w.ADMIN), artifact_id)
    except ArtifactNotFoundError:
        return False
    return True


@pytest.mark.parametrize("how", ["deleted", "lost", "outage"])
async def test_a_record_that_goes_while_the_report_is_written_leaves_nothing(monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    """Its deletion looked for files made from it before this one was there."""
    records = tickets("a", 2)
    place = Place(records)
    real = place.blobs.save_versioned_artifact_to_storage

    async def meanwhile(**kw: Any) -> Any:  # noqa: ANN401
        if how == "deleted":
            place.graph.nodes[RECORDS][records[0].id]["isDeleted"] = True
        elif how == "lost":
            place.graph.lost.add((w.ADMIN, records[0].id))
        else:
            place.graph.failing.add("get_nodes_by_field_in")
        return await real(**kw)

    monkeypatch.setattr(place.blobs, "save_versioned_artifact_to_storage", meanwhile)
    with served.serving(monkeypatch), pytest.raises(Exception, match=r".*") as failed:
        await place.make(_of(NUMBER), ME)
    assert isinstance(failed.value, RecordsChanged) is (how != "outage")
    assert not place.graph.nodes[ARTIFACTS] and not place.blobs.documents
    assert not place.graph.edges[CollectionNames.PERMISSION.value]


@pytest.mark.parametrize("how", ["fails", "is refused", "is cancelled", "lands and is said to fail"])
@pytest.mark.parametrize("nth", range(4))
async def test_a_write_that_is_cut_leaves_nothing(monkeypatch: pytest.MonkeyPatch, nth: int, how: str) -> None:
    place, done = Place(tickets("a", 2)), []

    def cut(real: Any) -> Any:  # noqa: ANN401
        async def write(*args: Any, **more: Any) -> Any:  # noqa: ANN401
            done.append(1)
            if len(done) - 1 != nth:
                return await real(*args, **more)
            if how == "is refused":
                return False
            if how == "lands and is said to fail":
                _ = await real(*args, **more)
            raise asyncio.CancelledError if how == "is cancelled" else ConnectionError("graph down")
        return write

    for name in ("batch_upsert_nodes", "batch_create_edges"):
        monkeypatch.setattr(place.graph, name, cut(getattr(place.graph, name)))
    with served.serving(monkeypatch), pytest.raises((ConnectionError, VersionSyncError, asyncio.CancelledError)):
        await place.make(_of(NUMBER), ME)
    assert len(done) == (4 if how == "is refused" else nth + 1)
    _nothing_left(place)


def _nothing_left(place: Place) -> None:
    assert not place.blobs.documents
    assert not place.graph.nodes[ARTIFACTS]
    assert not [r for r in place.graph.nodes[RECORDS].values() if r["recordType"] == "ARTIFACT"]
    assert not place.graph.edges[CollectionNames.PERMISSION.value]


async def test_what_its_owner_may_open_is_read_anew_once_a_report_was_taken_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """Their edge was there until the write after it failed: what was read of their access meanwhile holds the report."""
    place, told = Place(tickets("a", 2)), []
    real = place.graph.batch_create_edges

    async def notify(org_id: str | None = None, *, user_ids: Iterable[str] = ()) -> None:
        told.append((org_id, list(user_ids)))
        _nothing_left(place)

    async def fails(edges: list[dict[str, Any]], collection: str, **more: Any) -> Any:  # noqa: ANN401
        if collection == CollectionNames.IS_OF_TYPE.value:
            assert place.graph.edges[CollectionNames.PERMISSION.value]
            raise ConnectionError("graph down")
        return await real(edges, collection, **more)

    monkeypatch.setattr(place.graph, "batch_create_edges", fails)
    monkeypatch.setattr(versioning, "notify_principals_changed", notify)
    with served.serving(monkeypatch), pytest.raises(ConnectionError):
        await place.make(_of(NUMBER), ME)
    assert told == [(w.ORG, [ME.asker])]


@pytest.mark.parametrize("at", ["storing the file", "writing the graph", "looking at it again"])
async def test_a_closed_page_leaves_no_report(monkeypatch: pytest.MonkeyPatch, at: str) -> None:
    """The request ends while something is on its way: that is waited for, by nobody, and then taken back."""
    place = Place(tickets("a", 2))
    owner, name = {
        "storing the file": (place.blobs, "save_versioned_artifact_to_storage"), "writing the graph": (place.graph, "batch_create_edges"),
        "looking at it again": (place.graph, "get_edge")}[at]
    real, reached, go_on = getattr(owner, name), asyncio.Event(), asyncio.Event()

    async def slow(*args: Any, **more: Any) -> Any:  # noqa: ANN401
        got = await real(*args, **more)      # it is done, and the request ends before anybody hears of it
        reached.set()
        await go_on.wait()
        return got

    monkeypatch.setattr(owner, name, slow)
    with served.serving(monkeypatch):
        making = asyncio.create_task(place.make(_of(NUMBER), ME))
        await reached.wait()
        making.cancel()
        with pytest.raises(asyncio.CancelledError):
            await making
        go_on.set()
        await asyncio.gather(*writer._UNDOING)
    _nothing_left(place)


async def test_nothing_goes_on_looking_once_no_report_can_be_made(monkeypatch: pytest.MonkeyPatch) -> None:
    """Who the maker is takes longer than an answer may: the making ends, and so does what it asked for."""
    place, ended = Place(tickets("a", 2)), asyncio.Event()

    async def never(*_: Any, **__: Any) -> Any:  # noqa: ANN401
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    with served.serving(monkeypatch):
        monkeypatch.setattr(served, "viewer", never)
        monkeypatch.setattr(evaluator, "KEYED_SECONDS", 0.05)
        monkeypatch.setattr(evaluator, "ANSWER_SECONDS", 0.05)
        with pytest.raises(evaluator.NamesUnread):
            await place.make(_of(NUMBER), ME)
        await asyncio.wait_for(ended.wait(), 2)
    _nothing_left(place)


async def test_a_file_that_cannot_be_taken_back_is_found_by_an_erase(monkeypatch: pytest.MonkeyPatch) -> None:
    """The record goes while the report is written, and storage refuses the delete."""
    place = Place(tickets("a", 2))
    real = place.blobs.save_versioned_artifact_to_storage

    async def meanwhile(**kw: Any) -> Any:  # noqa: ANN401
        place.graph.nodes[RECORDS]["a-000"]["isDeleted"] = True
        place.blobs.purge_error = ConnectionError("storage down")
        return await real(**kw)

    monkeypatch.setattr(place.blobs, "save_versioned_artifact_to_storage", meanwhile)
    with served.serving(monkeypatch), pytest.raises(RecordsChanged):
        await place.make(_of(NUMBER), ME)
    assert len(place.blobs.documents) == 1
    place.blobs.purge_error = None
    assert (await ArtifactEraser(place.graph, place.blobs).redact_records(w.ORG, ["a-000"], [])).blobs == 1
    assert not place.blobs.documents


@pytest.mark.parametrize("nth", [2, 3])
async def test_while_storage_keeps_the_file_the_graph_keeps_what_names_it(monkeypatch: pytest.MonkeyPatch, nth: int) -> None:
    """A write of the graph fails once the record is there, and storage refuses the delete."""
    place, done = Place(tickets("a", 2)), []

    def cut(real: Any) -> Any:  # noqa: ANN401
        async def write(*args: Any, **more: Any) -> Any:  # noqa: ANN401
            done.append(1)
            if len(done) - 1 == nth:
                place.blobs.purge_error = ConnectionError("storage down")
                raise ConnectionError("graph down")
            return await real(*args, **more)
        return write

    for name in ("batch_upsert_nodes", "batch_create_edges"):
        monkeypatch.setattr(place.graph, name, cut(getattr(place.graph, name)))
    with served.serving(monkeypatch), pytest.raises(ConnectionError):
        await place.make(_of(NUMBER), ME)
    assert len(place.blobs.documents) == 1
    place.blobs.purge_error = None
    assert (await ArtifactEraser(place.graph, place.blobs).redact_records(w.ORG, ["a-000"], [])).blobs == 1
    assert not place.blobs.documents


async def test_every_place_is_given_back_when_a_part_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    place = Place(tickets("a", 2))
    with served.serving(monkeypatch):
        place.leases.down = True
        with pytest.raises(LimitsUnavailable):
            await place.make(_of(NUMBER), ME)
        place.leases.down = False
        for _ in range(60):
            try:
                await place.make(_of(NUMBER), ME)
            except OverLimit:
                break
        assert place.leases.places("answers") == 0


async def test_no_line_holds_a_word_of_a_report(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    canary = "zz-canary-73"
    records = tickets("a", 2, labels=(canary,))
    for record in records:
        record.name = f"{canary} title"
    caplog.set_level(logging.DEBUG)
    place = Place(records)
    tiles = ({**TABLE, "title": f"{canary} tile", "query": "canary_q"}, {**TEXT, "text": canary})
    with served.serving(monkeypatch):
        report = await place.make(
            served.definition(list(tiles), {"canary_q": (TICKETS, {"field": "labels", "in": [canary]})}, title=canary), ME)
        assert canary in json.dumps(await place.content(report))
        with pytest.raises(TooManySources):
            monkeypatch.setattr(writer, "MOST_SOURCES", 1)
            await place.make(served.definition(list(tiles), {"canary_q": (TICKETS,)}, title=canary), ME)
    assert any(r.getMessage() == "dashboards.report_made" for r in caplog.records)
    assert_text_free(caplog.records, canary, "canary_q")
