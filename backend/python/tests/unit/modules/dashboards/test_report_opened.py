"""A stored report as each person is shown it: only what the registry gives them, and the people in it by the names they may
see themselves, now."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.dashboards import describe, opened
from app.modules.dashboards.opened import NoSuchReport, ReportClosed
from app.modules.dashboards.report import UnknownReport
from app.modules.retrieval.person_identity import MAX_PERSON_NODES
from app.services.artifact_registry.erasure import ArtifactEraser
from app.services.artifact_registry.versioning import compute_content_hash
from app.utils import clock
from tests.unit.modules.dashboards import served
from tests.unit.modules.dashboards.reports import (
    ARTIFACTS,
    RECORDS,
    SHARED_AT,
    TILE,
    USERS,
    Place,
)
from tests.unit.modules.dashboards.worlds import TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

STORED = Path(__file__).parent / "stored_reports"

if TYPE_CHECKING:
    from app.modules.dashboards.report import Report

MAKER, READER = w.ADMIN, w.RESTRICTED
MINE = (TICKETS, {"person": {"role": "assignee", "ids": [w.COLLEAGUE]}})
NUMBER = {**TILE, "type": "number", "query": "mine"}
BAR = {**TILE, "type": "bar", "group_by": {"person_role": "assignee"}}
TITLE = "How the pilot at Initech stands"
# On a record of its own, which no report here counts, so that a person is shown for that one alone.
OPEN_TO_READER = {"direct": frozenset({READER}), "container": f"c-{w.SENTINEL}"}


def _definition(*tiles: dict[str, Any]) -> Any:  # noqa: ANN401
    known = {"mine": MINE, "q": (TICKETS,)}
    return served.definition(list(tiles), {name: known[name] for name in sorted({tile["query"] for tile in tiles})}, title=TITLE)


def _place(**more: Any) -> Place:  # noqa: ANN401
    return Place(tickets("a", 2, people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)], **more))


async def _made(place: Place, *tiles: dict[str, Any], readers: tuple[str, ...] = (READER,)) -> Report:
    report = await place.make(_definition(*(tiles or (NUMBER, BAR))), t.Request(MAKER))
    await place.give(report, *readers)
    return report


def _said(tile: dict[str, Any]) -> str:
    return "".join(word["text"] for word in tile["sentence"])


def _calls(place: Place, person: str, name: str) -> None:
    """The directory calls them ``name`` from now on; what their records said of them stays."""
    real = place.store.get_person_nodes

    async def nodes(*args: Any, **more: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return [{**n, "name": name} if n["id"] == person else n for n in await real(*args, **more)]

    place.store.get_person_nodes = nodes  # type: ignore[method-assign]


async def test_people_are_called_what_the_reader_may_call_them_now(monkeypatch: pytest.MonkeyPatch) -> None:
    place = _place()
    with served.serving(monkeypatch):
        report = await _made(place)
        assert "Colleague" not in (await place.stored(report)).decode()
        _calls(place, w.COLLEAGUE, "New Name")
        for who in (MAKER, READER):
            number, bar = (shown := await place.open(report, who))["tiles"]
            assert "New Name" in _said(number) and {"text": "New Name", "kind": "person"} in number["sentence"]
            assert [(g["label"], g["count"]) for g in bar["groups"]] == [("New Name", 2)]
            assert (shown["title"], shown["namesUnread"], shown["own"]) == (TITLE, False, who == MAKER)
            assert number["value"] == 2


async def test_whoever_is_not_shown_reads_as_an_id_of_nobody(monkeypatch: pytest.MonkeyPatch) -> None:
    """The maker is shown them, by the same report, at the same moment."""
    shown = {}
    for case in ("hidden", "nobody"):
        place = _place()
        with served.serving(monkeypatch):
            report = await _made(place)
            if case == "hidden":
                # None of the reader's records holds them any more: the tickets were given to somebody else.
                for record in place.store.records.values():
                    record.people = []
            else:
                async def nobody(*_: Any, **__: Any) -> list[dict[str, Any]]:  # noqa: ANN401
                    return []
                monkeypatch.setattr(place.store, "get_person_nodes", nobody)
            shown[case] = {**await place.open(report, READER), "id": ""}
    assert shown["hidden"] == shown["nobody"]
    number, bar = shown["hidden"]["tiles"]
    assert "a person" in _said(number)
    assert [(g["label"], g["count"], "nameUnread" in g) for g in bar["groups"]] == [(None, 2, False)]
    assert shown["hidden"]["namesUnread"] is False
    assert w.COLLEAGUE not in json.dumps(shown)


async def test_while_records_cannot_be_read_somebody_hidden_still_reads_as_an_id_of_nobody(monkeypatch: pytest.MonkeyPatch) -> None:
    """What people stand on is looked up for somebody who exists alone; that it failed must not say that they do."""
    async def down(*_: Any, **__: Any) -> Any:  # noqa: ANN401
        raise ConnectionError("graph down")

    async def nobody(*_: Any, **__: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return []

    shown = {}
    for case in ("hidden", "nobody"):
        place = _place()
        with served.serving(monkeypatch):
            report = await _made(place)
            for record in place.store.records.values():
                record.people = []
            if case == "nobody":
                monkeypatch.setattr(place.store, "get_person_nodes", nobody)
            monkeypatch.setattr(place.store, "get_permitted_entity_records", down)
            shown[case] = {**await place.open(report, READER), "id": ""}
    assert shown["hidden"] == shown["nobody"]
    assert shown["hidden"]["namesUnread"] is True


async def test_two_readers_are_told_different_names_of_one_report(monkeypatch: pytest.MonkeyPatch) -> None:
    """A person is named by any record that the reader can open and that holds them, not by the counted ones."""
    other = tickets("b", 1, people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)], **OPEN_TO_READER)
    place = Place([*tickets("a", 2, people=[w.person_on(w.ASSIGNEE, w.COLLEAGUE)]), *other])
    with served.serving(monkeypatch):
        report = await _made(place, NUMBER, readers=(READER, w.NO_ACCESS))
        for record in place.store.records.values():
            if record.id.startswith("a"):
                record.people = []
        told = {who: _said((await place.open(report, who))["tiles"][0]) for who in (READER, w.NO_ACCESS)}
    assert "Colleague" in told[READER]
    assert "Colleague" not in told[w.NO_ACCESS] and "a person" in told[w.NO_ACCESS]


async def test_the_maker_is_you_to_themselves(monkeypatch: pytest.MonkeyPatch) -> None:
    place = Place(tickets("a", 2, people=[w.person_on(w.ASSIGNEE, MAKER)]))
    mine = served.definition([{**TILE, "type": "number"}], {"q": (TICKETS, {"person": {"role": "assignee", "ids": ["me"]}})}, title=TITLE)
    with served.serving(monkeypatch):
        report = await place.make(mine, t.Request(MAKER))
        await place.give(report, READER)
        told = {who: _said((await place.open(report, who))["tiles"][0]) for who in (MAKER, READER)}
    assert " you" in told[MAKER] and "the person who made this report" not in told[MAKER]
    assert "the person who made this report" in told[READER] and " you" not in told[READER]


@pytest.mark.parametrize("broken", ["the directory", "the records", "too slow", "the access"])
async def test_names_that_could_not_be_read_are_said_as_that(monkeypatch: pytest.MonkeyPatch, broken: str) -> None:
    """"A person" would say that there is nobody the reader is shown. The numbers stay."""
    place = _place()

    async def down(*_: Any, **__: Any) -> Any:  # noqa: ANN401
        raise ConnectionError("graph down")

    async def never(*_: Any, **__: Any) -> Any:  # noqa: ANN401
        await asyncio.sleep(3600)

    with served.serving(monkeypatch) as passed:
        report = await _made(place)
        before = passed()
        if broken == "the directory":
            monkeypatch.setattr(place.store, "get_person_nodes", down)
        elif broken == "the records":
            monkeypatch.setattr(place.store, "get_permitted_entity_records", down)
        elif broken == "too slow":
            monkeypatch.setattr(place.store, "get_permitted_entity_records", never)
        else:
            monkeypatch.setattr(place.store, "get_entity_access_context", down)
        number, bar = (shown := await place.open(report, READER))["tiles"]
        assert passed() - before <= opened.NAMING_SECONDS
    assert shown["namesUnread"] is True
    assert "a person whose name could not be read" in _said(number)
    assert [(g["label"], g["count"], g.get("nameUnread")) for g in bar["groups"]] == [(None, 2, True)]
    assert number["value"] == 2


@pytest.mark.parametrize("off", ["people", "record queries", "dashboards", "the build's switch"])
async def test_a_report_stays_readable_while_something_is_off_and_says_that_names_are_not_read(
    monkeypatch: pytest.MonkeyPatch, off: str,
) -> None:
    """Without a word of it the reader would take "a person" for somebody who is hidden from them."""
    place = _place()
    with served.serving(monkeypatch):
        report = await _made(place)
        if off == "the build's switch":
            monkeypatch.setattr("app.modules.dashboards.availability.DASHBOARDS_AVAILABLE", False)
        shown = await place.open(report, READER, **{
            "people": {"KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES": False}, "record queries": {"KNOWLEDGE_GRAPH_RECORD_QUERY": False},
            "dashboards": {"ENABLE_DASHBOARDS": False}}.get(off, {}))
    number, bar = shown["tiles"]
    assert number["value"] == 2
    if off == "dashboards":
        # The organisation's own switch says who makes dashboards, not who is named.
        assert (shown["namesUnread"], "Colleague" in _said(number)) == (False, True)
        return
    assert "Colleague" not in json.dumps(shown)
    assert (shown["namesUnread"], bar["groups"][0].get("nameUnread")) == (True, True)
    assert "a person whose name could not be read" in _said(number)


@pytest.mark.parametrize("version", sorted(p.name.removesuffix(".json") for p in STORED.glob("v[0-9]*.json") if ".opened" not in p.name))
async def test_a_report_stored_by_any_version_is_opened(monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    """Stored reports are never written again, so what reads them reads every version there was. The answer is what the page's
    own test draws (``frontend/app/(main)/artifacts/report/__tests__/report-page.test.tsx``)."""
    place = _place()
    with served.serving(monkeypatch):
        report = await _made(place)
        stored = (STORED / f"{version}.json").read_bytes()
        place.blobs.documents[place.graph.nodes[RECORDS][report.artifact_id]["externalRecordId"]]["content"] = stored
        place.graph.nodes[ARTIFACTS][report.artifact_id]["contentHash"] = compute_content_hash(stored)
        shown = await place.open(report, READER)
        mine = await place.open(report, MAKER)
    assert {**shown, "id": "a-1"} == json.loads((STORED / f"{version}.opened.json").read_text())
    number, by_person = shown["tiles"][0], next(tile for tile in shown["tiles"] if "person_role" in tile.get("group_by", {}))
    assert "assignee is Colleague" in _said(number) and "reporter is the person who made this report" in _said(number)
    assert "reporter is you" in _said(mine["tiles"][0])
    assert [(g["label"], g["count"]) for g in by_person["groups"]] == [("Colleague", 3)]


async def test_everybody_of_a_large_report_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """One read of the directory gives MAX_PERSON_NODES at the most and says nothing of the rest."""
    people = [{"role": w.ASSIGNEE, "id": f"p-{n:03}", "name": f"Person {n}", "email": f"p{n}@org.test"} for n in range(MAX_PERSON_NODES + 30)]
    store = served.Store(tickets("a", 1, people=people))
    listed = {p["id"]: {"id": p["id"], "collection": CollectionNames.PEOPLE.value, "name": p["name"], "email": p["email"]} for p in people}

    async def nodes(_org_id: str, ids: list[str], *, limit: int) -> list[dict[str, Any]]:
        return [listed[i] for i in ids if i in listed][:limit]

    monkeypatch.setattr(store, "get_person_nodes", nodes)
    with served.serving(monkeypatch):
        viewer = await served.viewer(store, t.Request(READER))
        names = await describe.name_people(viewer, [p["id"] for p in people], clock.monotonic() + opened.NAMING_SECONDS)
    assert names == {p["id"]: p["name"] for p in people}


async def test_a_closed_report_says_who_shared_it_and_when_and_nothing_else(monkeypatch: pytest.MonkeyPatch) -> None:
    """Why it is closed is told to nobody, its maker included: a deleted record and one that was closed read the same."""
    refusals = []
    for fate in ("closed", "in the trash", "deleted", "deleted and erased"):
        place = _place()
        place.graph.nodes[USERS][MAKER]["fullName"] = "Ada Maker"
        with served.serving(monkeypatch):
            report = await _made(place)
            victim = min(place.sources(report))
            if fate == "closed":
                place.graph.lost |= {(MAKER, victim), (READER, victim)}
            elif fate == "in the trash":
                place.graph.nodes[RECORDS][victim]["isDeleted"] = True
            else:
                del place.graph.nodes[RECORDS][victim]
                place.graph.lost |= {(MAKER, victim), (READER, victim)}
                if fate.endswith("erased"):
                    await ArtifactEraser(place.graph, place.blobs).redact_records(w.ORG, [victim], [])
            asked = []

            async def nothing_is_looked_up(*_: Any, _asked: list[Any] = asked, **__: Any) -> Any:  # noqa: ANN401
                _asked.append(1)

            monkeypatch.setattr(opened, "name_people", nothing_is_looked_up)
            told = {}
            for who in (MAKER, READER):
                with pytest.raises(ReportClosed) as refused:
                    await place.open(report, who)
                told[who] = vars(refused.value)
                assert TITLE not in f"{refused.value!r} {refused.value}"
            assert asked == []
            monkeypatch.undo()
            refusals.append(told)
    assert refusals[0] == {MAKER: {"own": True, "shared_by": None, "shared_at": None},
                           READER: {"own": False, "shared_by": "Ada Maker", "shared_at": SHARED_AT}}
    assert all(told == refusals[0] for told in refusals)


async def test_what_was_never_given_to_somebody_does_not_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    place = _place()
    with served.serving(monkeypatch):
        report = await _made(place, readers=())
        file = await _made(place)
        place.graph.nodes[ARTIFACTS][file.artifact_id]["artifactType"] = "DOCUMENT"
        for asked, who in ((report, READER), ("no-such-id", READER), (file, READER), (file, MAKER)):
            with pytest.raises(NoSuchReport):
                await place.open(asked, who)
        # Closed for its owner, another kind of file still does not exist here.
        place.graph.lost |= {(MAKER, i) for i in place.sources(file)}
        with pytest.raises(NoSuchReport):
            await place.open(file, MAKER)


@pytest.mark.parametrize("stored", [b'{"schemaVersion": 2, "title": "of tomorrow"}', b"not json"])
async def test_a_report_this_build_does_not_know_is_refused(monkeypatch: pytest.MonkeyPatch, stored: bytes) -> None:
    place = _place()
    with served.serving(monkeypatch):
        report = await _made(place)
        document = place.blobs.documents[place.graph.nodes[RECORDS][report.artifact_id]["externalRecordId"]]
        document.update(content=stored)
        place.graph.nodes[ARTIFACTS][report.artifact_id]["contentHash"] = hashlib.sha256(stored).hexdigest()
        with pytest.raises(UnknownReport):
            await place.open(report, READER)
