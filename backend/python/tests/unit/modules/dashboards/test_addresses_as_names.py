"""Some sources send a person's e-mail address as their name. Of somebody outside the organisation no dashboard shows it: not in
a sentence, a bar or a stored report, and not in what is sent to the page or to the chat beside them."""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.dashboards.contract import REFUSED_CHARACTERS
from tests.unit.modules.dashboards import in_run, served
from tests.unit.modules.dashboards.reports import TILE, Place
from tests.unit.modules.dashboards.web import Service, web
from tests.unit.modules.dashboards.worlds import TICKETS, tickets
from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference import world as w

DOMAIN = "customer.example"
# What a source sends for the two people, and what the stores give for an email they do not hold: PostgreSQL and Neo4j both None.
SENT: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "in both fields": ({"name": f"Ada@{DOMAIN}", "email": f"ada@{DOMAIN}"}, {"name": f"bob@{DOMAIN}", "email": f"bob@{DOMAIN}"}),
    "as the name alone": ({"name": f"ada@{DOMAIN}", "email": None}, {"name": f"bob@{DOMAIN}", "email": ""}),
    "beside a name": ({"name": f"Ada <ada@{DOMAIN}>", "email": None}, {"name": f" bob@{DOMAIN} (Bob)", "email": None}),
    **{how: ({"name": spelled.format("ada"), "email": None}, {"name": spelled.format("bob"), "email": None}) for how, spelled in {
        "with a thin space": "{}@\u200acustomer.example", "with a space that does not break": "{}@\u00a0customer.example",
        "with spaces": "{} @ customer.example", "with a space after the dot": "{}@customer. example", "without a dot": "{}@customer",
        "with another @": "{}\uff20customer.example", "with a small @": "{}\ufe6bcustomer.example", "with another dot": "{}@customer\u3002example",
        "with a wide dot": "{}@customer\uff0eexample", "with brackets inside": "{}@<customer.example>", "as code": "{}%40customer.example",
    }.items()},
    "in words": ({"name": f"ada at {DOMAIN}", "email": f"ada@{DOMAIN}"}, {"name": f"Bob, {DOMAIN}", "email": f"bob@{DOMAIN}"}),
    "with what nobody sees in it": ({"name": f"ada@\n{DOMAIN}", "email": None}, {"name": f"bob\u202e@\u2028{DOMAIN}", "email": None}),
}
ONE, OTHER = "p-one", "p-other"
MAKER, READER = w.ADMIN, w.RESTRICTED
BAR = {**TILE, "type": "bar", "group_by": {"person_role": "assignee"}}


class Directory(served.Store):
    """A store whose tickets are held by people outside the organisation. A node and a ticket's person have the shape both
    stores give them."""

    def __init__(self, sent: tuple[dict[str, Any], dict[str, Any]], collection: str = CollectionNames.PEOPLE.value) -> None:
        self.nodes = [{"id": i, "collection": collection, **person} for i, person in zip((ONE, OTHER), sent, strict=True)]
        one, other = ({"role": w.ASSIGNEE, **node} for node in self.nodes)
        super().__init__([*tickets("one", 2, people=[one]), *tickets("other", 2, people=[other])])

    async def get_person_nodes(self, org_id: str, ids: list[str], *, limit: int = 200) -> list[dict[str, Any]]:
        return [*(dict(n) for n in self.nodes if n["id"] in ids), *await super().get_person_nodes(org_id, ids, limit=limit)][:limit]


def _by(*ids: str) -> tuple[dict[str, Any], ...]:
    return (TICKETS, {"person": {"role": "assignee", "ids": list(ids)}})


NUMBER = {**TILE, "type": "number", "query": "one"}


def _definition(*tiles: dict[str, Any]) -> Any:  # noqa: ANN401
    known = {"one": _by(ONE), "both": _by(ONE, OTHER), "q": (TICKETS,)}
    return served.definition(list(tiles), {name: known[name] for name in sorted({tile["query"] for tile in tiles})})


def _holds_no_address(sent: object) -> None:
    """Looked for in all of it, whatever it is called there, and as a page shows it."""
    text = REFUSED_CHARACTERS.sub("", json.dumps(sent, ensure_ascii=False).replace("\\n", "")).casefold()
    assert "customer" not in text, text
    assert not [at for at in "@\uff20\ufe6b" if at in text]


def _said(tile: dict[str, Any]) -> str:
    return "".join(word["text"] for word in tile["sentence"])


@pytest.fixture(params=SENT, ids=str)
def store(request: pytest.FixtureRequest) -> Directory:
    return Directory(SENT[request.param])


async def test_the_words_of_a_dashboard_and_the_names_sent_beside_them(monkeypatch: pytest.MonkeyPatch, store: Directory) -> None:
    with web(monkeypatch):
        got = await Service(store).post(
            "describe", {"definition": _definition(NUMBER, {**NUMBER, "query": "both"}).data, "timezone": "UTC"}, who=READER)
    body = got.json()
    _holds_no_address(body)
    one, both = body["tiles"]
    assert _said(one).endswith("assignee is a person")
    assert _said(both).endswith("assignee is one of a person, a person")
    # They are shown to this reader, so a copy of the dashboard keeps them and its owner has nothing to repair.
    assert {n["id"]: n["name"] for n in body["names"]} == {ONE: "", OTHER: ""}
    assert [tile["namesNothingYouCanOpen"] for tile in (one, both)] == [False, False]


async def test_the_live_bars_and_the_sentence_beside_a_number(monkeypatch: pytest.MonkeyPatch, store: Directory) -> None:
    with web(monkeypatch):
        service, body = Service(store), {"definition": _definition(NUMBER, {**BAR, "query": "q"}).data, "timezone": "UTC"}
        number, bar = [(await service.post("evaluate", {**body, "tiles": [ref]}, who=READER)).json() for ref in ("t1", "t2")]
    _holds_no_address([number, bar])
    assert (number["tiles"][0]["value"], _said(number["tiles"][0]).endswith("assignee is a person")) == (2, True)
    # Two people are two bars, and a reader can tell which is which: by their id, for nothing else of them may be said.
    assert [(g["label"], g["count"]) for g in bar["tiles"][0]["groups"]] == [
        (f"unnamed (not a member, in Tracker, id {i})", 2) for i in (ONE, OTHER)]


async def test_a_report_as_it_is_stored_and_as_it_is_opened(monkeypatch: pytest.MonkeyPatch, store: Directory) -> None:
    place = Place([], store)
    with served.serving(monkeypatch):
        report = await place.make(_definition(NUMBER, {**BAR, "query": "q"}), t.Request(MAKER))
        await place.give(report, READER)
        _holds_no_address((await place.stored(report)).decode())
        for who in (MAKER, READER):
            shown = await place.open(report, who)
            _holds_no_address(shown)
            number, bar = shown["tiles"]
            assert _said(number).endswith("assignee is a person")
            # The page calls the first bar without a name "A person" and the second "Another person".
            assert [(g["key"], g["count"], bool(g["label"]), "nameUnread" in g) for g in bar["groups"]] == [
                ("1", 2, False, False), ("2", 2, False, False)]
            assert shown["namesUnread"] is False


async def test_a_report_made_while_they_had_a_name(monkeypatch: pytest.MonkeyPatch, store: Directory) -> None:
    """It holds their id, and a stored report is never written again."""
    sent = [node["name"] for node in store.nodes]
    place = Place([], store)
    for node, name in zip(store.nodes, ("Ada", "Bob"), strict=True):
        node["name"] = name
    for record in store.records.values():
        record.people = [{**p, "name": "Ada" if p["id"] == ONE else "Bob"} for p in record.people]
    with served.serving(monkeypatch):
        report = await place.make(_definition(NUMBER, {**BAR, "query": "q"}), t.Request(MAKER))
        await place.give(report, READER)
        named = await place.open(report, READER)
        for node, name in zip(store.nodes, sent, strict=True):
            node["name"] = name
        shown = await place.open(report, READER)
    assert {"text": "Ada", "kind": "person"} in named["tiles"][0]["sentence"]
    assert {g["label"] for g in named["tiles"][1]["groups"]} == {"Ada", "Bob"}
    _holds_no_address(shown)
    assert _said(shown["tiles"][0]).endswith("assignee is a person")


async def test_what_the_chat_is_told_and_what_its_card_is_sent(monkeypatch: pytest.MonkeyPatch, store: Directory) -> None:
    bar = {"type": "bar", "title": "By person", "width": "half", "query": "q", "group_by": {"person_role": "assignee"}}
    asked = in_run.dashboard(in_run.COUNT, bar, where=list(_by(ONE, OTHER)))
    with in_run.offering(monkeypatch):
        context = in_run.chat(store)
        seen = await in_run.preview(context, asked)
        proposed = await in_run.propose(context, asked)
    assert seen.success and proposed.success and context.event_sink.proposed
    _holds_no_address([seen.data, proposed.data, context.event_sink.frames])
    assert "assignee is one of a person, a person" in json.dumps(seen.data)


async def test_whoever_has_a_name_or_is_a_member_is_called_by_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The control, while the installation shows emails: a name without an address stays, and so does a member's own, whatever it holds."""
    asked = {"definition": _definition({**NUMBER, "query": "both"}).data, "timezone": "UTC"}
    names = []
    with web(monkeypatch):
        for of in (Directory(({"name": "Ada", "email": f"ada@{DOMAIN}"}, {"name": "Bob @ Acme", "email": None})),
                   Directory(SENT["in both fields"], CollectionNames.USERS.value)):
            body = (await Service(of).post("describe", asked, who=READER)).json()
            names.append([n["name"] for n in body["names"]])
    assert names == [["Ada", "Bob @ Acme"], [f"Ada@{DOMAIN}", f"bob@{DOMAIN}"]]


async def test_a_members_address_is_no_name_where_emails_are_hidden(monkeypatch: pytest.MonkeyPatch, store: Directory) -> None:
    """Accounts made by an invitation often have it for a name. One with a name of their own keeps it."""
    monkeypatch.setenv("HIDE_EMAIL", "true")
    members = Directory(tuple({k: v for k, v in node.items() if k in ("name", "email")} for node in store.nodes), CollectionNames.USERS.value)
    asked = {"definition": _definition(NUMBER, {**BAR, "query": "q"}).data, "timezone": "UTC"}
    with web(monkeypatch):
        service = Service(members)
        described = (await service.post("describe", asked, who=READER)).json()
        number, bar = [(await service.post("evaluate", {**asked, "tiles": [ref]}, who=READER)).json()["tiles"][0] for ref in ("t1", "t2")]
        _holds_no_address([described, number, bar])
        assert _said(number).endswith("assignee is a person")
        assert [(g["label"], g["count"]) for g in bar["groups"]] == [(f"unnamed (in Tracker, id {i})", 2) for i in (ONE, OTHER)]
        named = Service(Directory(({"name": "Ada", "email": f"ada@{DOMAIN}"}, {"name": "Bob", "email": None}), CollectionNames.USERS.value))
        names = (await named.post("describe", asked, who=READER)).json()["names"]
    assert [n["name"] for n in names] == ["Ada"]
