"""Scenario 4: Dana loses access, an item becomes restricted, a folder moves. The very next question no longer uses it."""

from __future__ import annotations

from typing import TYPE_CHECKING

from folders import all_is_offered

if TYPE_CHECKING:
    from world import World


def test_a_grant_is_removed(world: World) -> None:
    note = world.crm.entry("note", "Plan", only=("dana", "omar"))
    file = world.crm.entry("file", "Contract", only=("dana", "omar"))
    world.push.entries(note, file)
    world.answers.compare(deep=True)
    for entry in (note, file):
        world.crm.share(entry, only=("omar",))
    world.push.sharing(note, file)
    world.answers.compare(deep=True)


def test_a_change_call_removes_at_once(world: World) -> None:
    """The urgent way: only what changes is sent."""
    note = world.crm.entry("note", "Plan", only=("dana", "omar"))
    world.push.entries(note)
    world.answers.compare()
    before = note.shared
    world.crm.share(note, only=("omar",))
    change = {"entity": "item", "id": note.id, "baseVersion": before, "version": note.shared, "add": [],
              "remove": [{"type": "user", "email": world.org.people["dana"].email}]}
    client = world.source.client
    assert client.push("/access/changes", "changes", [change])[0]["access"] == "applied"
    world.answers.compare(deep=True)
    assert client.push("/access/changes", "changes", [change])[0]["access"] == "unchanged", "a repeat is safe"


def test_an_item_becomes_restricted(world: World) -> None:
    acme = world.crm.folder("Acme", only=("dana", "omar"))
    note = world.crm.entry("note", "Plan", acme)
    world.push.everything()
    world.answers.compare(deep=True)
    before = note.sharing
    world.crm.share(note, also=("omar",), both=True)
    if not all_is_offered(world, note):  # the other way to restrict it
        assert world.crm.readers(note.id) == {"omar"}
        note.sharing = before
        world.answers.compare()
        world.crm.share(note, only=("omar",))
    world.push.sharing(note)
    world.answers.compare(deep=True)


def test_a_folder_moves_to_a_narrower_place(world: World) -> None:
    wide, narrow = world.crm.folder("Wide", only=("dana", "omar")), world.crm.folder("Narrow", only=("omar",))
    inner = world.crm.folder("Inner", wide)
    world.crm.entry("note", "Plan", inner)
    world.crm.entry("file", "Contract", inner)
    world.push.everything()
    world.answers.compare(deep=True)
    world.crm.move(inner, narrow)
    world.push.folders(inner)
    world.answers.compare(deep=True)


def test_a_move_says_who_may_read_there_or_does_not_happen(world: World) -> None:
    """Without it, a move could open something to the readers of the new place. Until it is said, all stays where it was."""
    crm, client = world.crm, world.source.client
    wide, narrow = crm.folder("Wide", only=("dana", "omar", "bob")), crm.folder("Narrow", only=("omar",))
    inner = crm.folder("Inner", narrow)
    note, deep = crm.entry("note", "Plan", narrow), crm.entry("file", "Contract", inner)
    world.push.everything()
    world.answers.compare(deep=True)
    for path, name, sent in (("/items", "items", world.push.item(note, world.push.content(note)) | {"container": wide.id}),
                             ("/containers", "containers", world.push.container(inner) | {"parent": wide.id})):
        del sent["access"]
        error = client.push(path, name, [sent | {"version": crm.now()}])[0]["error"]
        assert (error["code"], error["retryable"]) == ("access_required", False)
        assert [f["field"] for f in error["fieldErrors"]] == ["access"]
    world.answers.compare(note, deep, deep=True)
    crm.move(note, wide)
    crm.move(inner, wide)
    world.push.folders(inner)
    world.push.entries(note)
    world.answers.compare(note, deep, deep=True)


def test_an_open_chat_does_not_use_it_any_more(world: World) -> None:
    """The earlier turn already named the shipping code, so the next one asks for the return code, never shown before."""
    note = world.crm.entry("note", "Plan", only=("dana",))
    world.push.entries(note)
    world.answers.learn("dana", note)
    dana = world.org.people["dana"]
    first = dana.ask(f"What is the shipping code of {note.word}?")
    assert note.code in first.said.lower()
    world.crm.share(note, only=())
    world.push.sharing(note)
    second = dana.ask(f"And what is the return code of {note.word}?", first.conversation)
    assert second.conversation == first.conversation
    assert note.second_code not in second.raw.lower(), "the open chat still reads it"
    assert world.answers.records[note.id] not in second.said, "the open chat still names it as a source"


def test_somebody_whose_login_is_closed_loses_everything_shared_by_name(world: World) -> None:
    """An address is sent only while an active account has it: closing the login takes every such grant away."""
    acme = world.crm.folder("Acme", only=("dana", "omar"))
    world.crm.entry("note", "Plan", acme)
    world.crm.entry("file", "Contract", only=("dana", "omar"))
    world.push.everything()
    world.answers.compare(deep=True)
    world.push.sharing(*world.crm.leaves("dana"))
    world.answers.compare(deep=True)


def test_a_late_old_push_does_not_bring_access_back(world: World) -> None:
    note = world.crm.entry("note", "Plan", only=("dana", "omar"))
    old = world.push.item(note, world.push.content(note))
    world.push.entries(note)
    world.answers.compare()
    world.crm.share(note, only=("omar",))
    world.push.sharing(note)
    late = world.source.client.push("/items", "items", [old])[0]
    assert late["access"] == "stale"
    assert late["error"]["code"] == "stale_access_version"
    world.answers.compare(deep=True)
