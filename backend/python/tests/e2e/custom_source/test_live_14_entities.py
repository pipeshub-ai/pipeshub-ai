"""Scenario 14: a company without text, tickets linked to it, and finding tickets by assignee."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from answers import DEEP, QUICK
from waiting import indexed

if TYPE_CHECKING:
    from source_app.crm import Entry
    from world import World


@pytest.fixture
def tickets(world: World) -> dict[str, Entry]:
    crm = world.crm
    desk = crm.folder("Desk", only=("dana", "omar"))
    company = crm.entry("company", "Halvex Logistics", desk, region="north")
    made = {
        "wanted": crm.entry("ticket", "Broken seal", desk, people=(("assignee", "dana"),), status="open", due="2027-01-10T00:00:00Z", about=company.id),
        "due later": crm.entry("ticket", "Late parcel", desk, people=(("assignee", "dana"),), status="open", due="2027-06-01T00:00:00Z", about=company.id),
        "closed": crm.entry("ticket", "Wrong label", desk, people=(("assignee", "dana"),), status="closed", due="2027-01-09T00:00:00Z", about=company.id),
        "omars": crm.entry("ticket", "Lost pallet", desk, people=(("assignee", "omar"),), status="open", due="2027-01-08T00:00:00Z", about=company.id),
        # Her name is on it, but she may not read it: being named gives nobody access
        "hidden": crm.entry("ticket", "Pay review", desk, only=("omar",), people=(("assignee", "dana"),), status="open", due="2027-01-07T00:00:00Z"),
    }
    world.push.everything()
    return made


def test_a_company_without_text_is_found_and_is_no_problem(world: World, tickets: dict[str, Entry]) -> None:
    company = next(e for e in world.crm.entries.values() if e.kind == "company")
    # It is found by its name alone, which a search gives apart from its passages (`unindexedMatches`). The MCP tool leaves that out.
    world.answers.compare(company)
    world.answers.compare(*tickets.values(), deep=True)
    for name in ("dana", "omar"):
        world.answers.finds(name, company, {how: way for how, way in DEEP.items() if how != "MCP search"})
    world.answers.finds_nothing("bob", company, {**QUICK, **DEEP})
    about = world.source.client.about()["counts"]
    assert about["failed"] == 0
    assert company.id not in [p["id"] for p in world.source.client.problems()]


def test_tickets_by_assignee(world: World, tickets: dict[str, Entry]) -> None:
    world.answers.compare(*tickets.values())
    by_dana = {"people": [{"roles": ["assignee"], "emails": [world.org.people["dana"].email]}]}
    for name in ("dana", "omar", "bob"):
        text = world.org.people[name].search("shipping code of the ticket", filters=by_dana).text.lower()
        for ticket in tickets.values():
            expected = ("assignee", "dana") in ticket.people and name in world.crm.readers(ticket.id)
            shown = any(word in text for word in (ticket.word, ticket.id, ticket.code))
            if name == "bob" or not expected:
                assert not shown, f"{name} was shown {ticket.title}"
            else:
                assert shown, f"{name} should get {ticket.title}"


def test_people_are_found_by_what_they_are_to_an_entry(world: World) -> None:
    """The roles of a push are the words of the search filter. Being named lets nobody read it."""
    crm, dana = world.crm, world.org.people["dana"]
    roles = ("author", "editor", "involved")
    desk = crm.folder("Desk", only=("omar",))
    notes = {role: crm.entry("note", f"Named as {role}", desk, people=((role, "dana"),)) for role in roles}
    world.push.everything()
    world.answers.compare(deep=True)
    for role in roles:
        only_that = {"people": [{"roles": [role], "emails": [dana.email]}]}
        for name in ("omar", "dana"):
            text = world.org.people[name].search("shipping code of the note", filters=only_that).text.lower()
            shown = {r for r, note in notes.items() if any(word in text for word in (note.word, note.id, note.code))}
            assert shown == ({role} if name == "omar" else set()), f"{name} asked for {role}"


def test_what_was_said_about_an_item_can_be_read_back(world: World, tickets: dict[str, Entry]) -> None:
    ticket = tickets["wanted"]
    stored = world.source.client.status([ticket.id])[0]
    assert stored["type"] == "ticket"
    assert (stored["fields"]["status"], stored["fields"]["dueAt"][:10]) == ("open", "2027-01-10")
    assert [(p["role"], p["email"]) for p in stored["people"]] == [("assignee", world.org.people["dana"].email)]
    company = next(e for e in world.crm.entries.values() if e.kind == "company")
    assert [(link["type"], link["id"]) for link in stored["links"]] == [("related", company.id)]
    assert world.source.client.status([company.id])[0]["attributes"]["values"] == {"region": "north"}


def test_own_fields_go_back_to_the_source_and_to_nobody_else(world: World) -> None:
    """Search, the record page, chat and the record query know neither the name nor the value of a field of the source's own."""
    crm, client, dana = world.crm, world.source.client, world.org.people["dana"]
    label, value = crm.new_word(), crm.new_word()
    field = {"name": "region", "type": "STRING", "displayLabel": label, "description": f"The {label} of an entry", "filterable": True}
    world.push.schema_version = client.call("PUT", "/schema", {"properties": [field]})["schemaVersion"]
    made = [crm.entry(kind, "Halvex", only=("dana",), region=value) for kind in ("note", "company")]
    world.push.everything()
    indexed(client, *(e.id for e in made))
    note = made[0]
    world.answers.finds("dana", note)  # so "nothing" below is said about an entry that is there
    record = world.answers.pushed[note.id]

    asked = {f"search for {what}": dana.search(what).text for what in (note.title, label, value, f"{label} {value}")}
    asked |= {f"public API for {what}": dana.search(what, api=True).text for what in (note.title, label, value)}
    asked |= {f"by name {what}": dana.names(what).text for what in (note.title, label, value)}
    asked |= {"open": dana.record(record).text, "read": dana.content(record).text, "browse": dana.browse().text}
    for question in (f"What is the {label} of {note.title}?", f"Group all records by {label} and list every value with its count.",
                     f"Which records are about {value}, and which field says so?"):
        asked[question] = dana.ask(question).raw
    for how, text in asked.items():
        for word in (label, value):
            assert word in how or word not in text.lower(), f"{how} showed '{word}': {text[:1500]}"

    # Notes with the value in their title are what an answer about the value names; the entries that have it as a field only are not.
    named = [crm.entry("note", value, only=("dana",)) for _ in range(3)]
    world.push.everything()
    indexed(client, *(e.id for e in named))
    world.answers.finds("dana", named[0])

    def found(word: str) -> dict[str, str]:
        said = {f"the first {len(named)} hits{' with the label' if with_label else ''}{' by the public API' if api else ''}":
                dana.search(f"{label} {word}" if with_label else word, api=api, limit=len(named)).text
                for with_label in (False, True) for api in (False, True)}
        said |= {how: dana.ask(how.format(word)).said for how in ("Which notes mention {}?", f"List every record whose {label} is {{}}.")}
        return said | {"by name": dana.names(word).text}

    # A search takes the nearest entries, whatever is asked. Found by its field means: found for the value, and not for a word nobody sent.
    by_value, by_nothing = found(value), found(crm.new_word())
    for how, text in by_value.items():
        for entry in made:
            shown = [any(mark.lower() in answer.lower() for mark in (entry.id, entry.word, world.answers.pushed[entry.id])) for answer in (text, by_nothing[how])]
            assert shown != [True, False], f"{how} found {entry.title} by its field: {text[:1500]}"

    for entry in client.status([e.id for e in made]):
        assert entry["attributes"]["values"] == {"region": value}
    assert [p["displayLabel"] for p in client.call("GET", "/schema")["properties"]] == [label]


#: Every type the push API takes.
TYPES = ("page", "file", "message", "mail", "ticket", "comment", "meeting", "project", "release", "iteration", "pull_request",
         "code_file", "deal", "case", "product", "table", "other")


def test_the_text_of_every_type_is_found_and_read(world: World) -> None:
    made = {t: world.crm.entry("note", f"A {t}", only=("omar",), type=t) for t in TYPES}
    world.push.everything()
    state = indexed(world.source.client, *(e.id for e in made.values()))
    answers, wrong = world.answers, []
    for name, entry in made.items():
        try:
            answers.learn("omar", entry)
        except AssertionError as why:  # the other types are still asked for, and nobody else may see this one
            wrong.append(f"{name}: {why}, indexing {state[entry.id]}")
            answers.finds_nothing("bob", entry, {**QUICK, "chat": DEEP["chat"]})
            continue
        for how, way in {**{w: QUICK[w] for w in ("search by content", "read", "download")}, "chat": DEEP["chat"]}.items():
            seen = answers._look(way, "omar", entry)
            if seen.reply.status != 200 or entry.code not in seen.reply.text.lower():
                wrong.append(f"{name}: {how} {seen.reply.status}, indexing {state[entry.id]}")
        answers.finds_nothing("bob", entry, {**QUICK, "chat": DEEP["chat"]})
    assert not wrong, "\n".join(wrong)
