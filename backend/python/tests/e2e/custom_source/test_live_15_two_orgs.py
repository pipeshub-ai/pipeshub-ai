"""Scenario 15: two orgs, each with a source of its own that holds the same ids, titles, folder names and partly the same text.

Each org finds its own copy and never the other's: not its text, record id, source or org, not by a direct link, not with
a session shown at the other's address. A change, a delete or a removal on one side leaves the other side as it was.
"""

from __future__ import annotations

import copy
import uuid
from typing import TYPE_CHECKING

import pytest
import requests
from answers import BY_RECORD, DEEP, QUICK, _shape
from people import NOT_FOUND
from world import make_world

if TYPE_CHECKING:
    from collections.abc import Iterator

    from source_app.crm import Entry
    from world import Install, World

EVERY_WAY = {**QUICK, **DEEP}


def twins(world: World, install: Install) -> World:
    """The same CRM in both orgs. Two of the three entries differ in the codes in their text, one is the same word for word."""
    crm = world.crm
    acme = crm.folder("Acme", only=("dana", "omar"))
    legal = crm.folder("Legal", acme, only=("dana",))
    crm.entry("note", "Plan", acme)
    crm.entry("note", "Contract", legal)
    crm.entry("note", "Notice", acme)
    other = make_world(install, install.second.new_source("the same again"))
    other.crm.folders, other.crm.entries = copy.deepcopy(crm.folders), copy.deepcopy(crm.entries)
    for entry in other.crm.entries.values():
        if not entry.title.startswith("Notice"):
            entry.code, entry.second_code = other.crm.new_word(), other.crm.new_word()
    for side in (world, other):
        side.push.everything()
    for side in (world, other):
        side.answers.compare(deep=True)
    return other


def nothing_crosses(ours: World, other: World) -> None:
    """Everybody of our org, the admin too, looks for everything of the other org, in every way."""
    assert ours.org.org_id != other.org.org_id
    for person in (*ours.org.people.values(), ours.org.admin):
        for entry in other.crm.entries.values():
            record = other.push.records[entry.id]
            for how, look in EVERY_WAY.items():
                seen = look(person, entry, record)
                if how in BY_RECORD:
                    never = look(person, entry, str(uuid.uuid4()))
                    assert seen.reply.refused, f"LEAK: {person.name} opened a record of the other org by {how}: {seen.reply.text[:500]}"
                    assert _shape(seen.reply, record) == _shape(never.reply), f"{how} tells that the record exists"
                no_marks(ours, other, seen.reply.text, f"{person.name}, {how}", seen.asked)
        no_marks(ours, other, person.browse().text, f"{person.name}, browse")


def no_marks(ours: World, other: World, text: str, where: str, asked: tuple[str, ...] = ()) -> None:
    text = text.lower()
    marks = {other.org.org_id, other.source.id}
    for entry in other.crm.entries.values():
        marks |= {other.push.records[entry.id], *_own_words(ours, entry)}
    for mark in marks - set(asked):
        assert mark.lower() not in text, f"LEAK: {where} showed '{mark}' of the other org: {text[:1500]}"


def _own_words(ours: World, entry: Entry) -> set[str]:
    """What only the other org's copy says."""
    twin = ours.crm.entries.get(entry.id)
    return {entry.code, entry.second_code} - ({twin.code, twin.second_code} if twin else set())


@pytest.fixture
def other(world: World, install: Install) -> Iterator[World]:
    yield twins(world, install)
    install.second.clean_up()


def test_each_side_finds_its_own_and_nothing_of_the_other(world: World, other: World) -> None:
    assert not set(world.push.records.values()) & set(other.push.records.values()), "two orgs share a record"
    nothing_crosses(world, other)
    nothing_crosses(other, world)


def test_a_session_of_the_other_org_opens_nothing_here(world: World, other: World) -> None:
    for ours, theirs in ((world, other), (other, world)):
        for person in (theirs.org.people["dana"], theirs.org.admin):
            assert person.org_id == theirs.org.org_id
            for record in ours.push.records.values():
                for path in (f"/api/v1/knowledgeBase/record/{record}", f"/api/v1/connectors/record/{record}/content",
                             f"/api/v1/knowledgeBase/stream/record/{record}"):
                    reply = requests.get(ours.org.address + path, headers={"Authorization": f"Bearer {person._session}"}, timeout=60)
                    assert reply.status_code in (401, *NOT_FOUND), f"LEAK: {path}: {reply.status_code}"
                    no_marks(theirs, ours, reply.text, path, (record,))


def test_the_push_api_knows_only_its_own_source(world: World, other: World) -> None:
    """The same id is another entry in each source, and an id only the other source has is unknown."""
    extra_folder = other.crm.folder("Only there", only=("dana",))
    extra = other.crm.entry("note", "Only there", extra_folder)
    other.push.folders(extra_folder)
    other.push.entries(extra)
    for side in (world, other):
        ids = list(side.crm.entries)
        for entry_id, state in zip(ids, side.source.client.status(ids), strict=True):
            assert state["state"] == "live"
            assert state.get("recordId", side.push.records[entry_id]) == side.push.records[entry_id]
    client = world.source.client
    assert client.status([extra.id])[0]["state"] == "unknown"
    assert client.status([extra_folder.id], "containers")[0]["state"] == "unknown"
    lost = world.crm.entry("note", "Lost", only=("dana",))
    into_theirs = world.push.item(lost, world.push.content(lost)) | {"container": extra_folder.id}
    assert client.push("/items", "items", [into_theirs])[0]["error"]["code"] == "container_not_found"
    world.crm.entries.pop(lost.id)
    nothing_crosses(world, other)


def test_what_one_side_does_leaves_the_other_as_it_was(world: World, other: World) -> None:
    plan, contract, notice = world.crm.entries.values()
    world.crm.rewrite(plan)
    world.push.entries(plan)
    world.crm.share(contract, only=("bob",))
    world.push.sharing(contract)
    world.crm.delete(notice)  # word for word the same text as the other org's
    world.push.deleted(notice)
    for side in (world, other):
        side.answers.compare(deep=True)
    world.crm.restore(notice)
    world.push.restored(notice)
    world.answers.compare(notice)
    world.org.remove(world.source)
    other.answers.compare(deep=True)
    for person in (*world.org.people.values(), world.org.admin):
        for record in (*world.push.records.values(), *other.push.records.values()):
            assert person.record(record).status in NOT_FOUND
