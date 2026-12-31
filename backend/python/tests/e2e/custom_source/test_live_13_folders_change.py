"""Scenario 13: the same folders, changing. Every inheriting file follows at once."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from folders import acme_folders, all_is_offered

if TYPE_CHECKING:
    from source_app.crm import Folder
    from world import World


@pytest.fixture
def folders(world: World) -> dict[str, Folder]:
    acme_folders(world)
    world.push.everything()
    world.answers.compare()
    return {f.title.split()[0].lower(): f for f in world.crm.folders.values()}


def test_a_folder_opens_and_closes(world: World, folders: dict[str, Folder]) -> None:
    legal = folders["legal"]
    world.crm.share(legal, also=())
    world.push.sharing(legal)
    world.answers.compare()
    world.crm.share(legal, only=("dana",))
    world.push.sharing(legal)
    world.answers.compare(deep=True)


def test_a_sub_folder_moves_and_comes_back(world: World, folders: dict[str, Folder]) -> None:
    drafts = folders["drafts"]
    for place in ("proposals", "legal"):
        world.crm.move(drafts, folders[place])
        world.push.folders(drafts)
        world.answers.compare(deep=place == "legal")


def test_both_needed_narrows(world: World, folders: dict[str, Folder]) -> None:
    proposals = folders["proposals"]
    before = proposals.sharing
    world.crm.share(proposals, also=("bob",), both=True)
    if not all_is_offered(world, proposals):
        proposals.sharing = before
        proposals.shared = world.crm.now()
        world.push.sharing(proposals)
        world.answers.compare(deep=True)
        return
    assert not world.crm.readers(proposals.id), "Bob is on the list but not in Acme, and the others are not on the list"
    world.push.sharing(proposals)
    world.answers.compare(deep=True)
    world.crm.share(proposals, also=("bob", "omar"), both=True)
    world.push.sharing(proposals)
    world.answers.compare()
    world.crm.share(proposals, also=("bob",))
    world.push.sharing(proposals)
    world.answers.compare()


def refused_at_once(world: World, path: str, name: str, entry: dict) -> dict:
    """Waiting would not help, so the answer says so, and the client does not wait."""
    client, waited = world.source.client, []
    sleep, client._sleep = client._sleep, waited.append
    result = client.push(path, name, [entry])[0]
    client._sleep = sleep
    assert result["error"]["retryable"] is False
    assert not waited
    return result["error"]


def test_a_sub_folder_before_its_parent_is_refused(world: World) -> None:
    """So is what lies in it. Nothing is stored and nobody finds anything; in the right order all of it arrives."""
    parent = world.crm.folder("Acme", only=("dana",))
    child = world.crm.folder("Early", parent)
    note = world.crm.entry("note", "Plan", child, also=("bob",))
    client = world.source.client
    error = refused_at_once(world, "/containers", "containers", world.push.container(child))
    assert error["code"] == "container_not_found"
    assert [f["field"] for f in error["fieldErrors"]] == ["parent"]
    error = refused_at_once(world, "/items", "items", world.push.item(note, world.push.content(note)))
    assert error["code"] == "container_not_found"
    assert [f["field"] for f in error["fieldErrors"]] == ["container"]
    states = client.status([child.id], "containers") + client.status([note.id])
    assert not {s["state"] for s in states} & {"live", "deleted"}
    parent.sharing.open_to, note.sharing.open_to = set(), set()  # nothing is stored, so nobody finds it
    world.answers.compare()
    parent.sharing.open_to, note.sharing.open_to = {"dana"}, {"bob"}
    world.push.everything()
    world.answers.compare(deep=True)


def test_a_note_moves_with_its_replies_and_they_follow_it(world: World, folders: dict[str, Folder]) -> None:
    """A reply lies where its note lies, so the note goes first."""
    note = world.crm.entry("note", "Question", folders["legal"])
    reply = world.crm.entry("note", "Reply", folders["legal"], under=note)
    world.push.entries(note, reply)
    world.answers.compare(note, reply)
    world.crm.move_with_replies(note, folders["proposals"])
    error = refused_at_once(world, "/items", "items", world.push.item(reply, world.push.content(reply)))
    assert error["code"] == "parent_in_other_container"
    world.push.entries(note, reply)
    world.answers.compare(note, reply, deep=True)


def test_a_sub_folder_and_its_parent_in_one_request(world: World) -> None:
    parent = world.crm.folder("Acme", only=("dana",))
    child = world.crm.folder("Inner", parent)
    results = world.source.client.push("/containers", "containers", [world.push.container(f) for f in (parent, child)])
    assert not [r for r in results if "error" in r]


def test_level_21_is_refused(world: World) -> None:
    deepest = world.crm.folder("Level 1", only=("dana",))
    for level in range(2, 21):
        deepest = world.crm.folder(f"Level {level}", deepest)
    note = world.crm.entry("note", "Plan", deepest)
    world.push.everything()
    world.answers.compare(note, deep=True)
    too_deep = world.crm.folder("Level 21", deepest)
    assert refused_at_once(world, "/containers", "containers", world.push.container(too_deep))["code"] == "too_deep"


def test_a_folder_does_not_go_into_itself(world: World, folders: dict[str, Folder]) -> None:
    moved = {**world.push.container(folders["acme"]), "parent": folders["drafts"].id, "version": world.crm.now()}
    assert refused_at_once(world, "/containers", "containers", moved)["code"] == "parent_cycle"
    world.answers.compare()
