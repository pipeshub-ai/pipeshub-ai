"""Scenario 24: Dana lost access, searched in vain, and is given it again. Search shows it within seconds, not when a saved list runs out."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

import pytest
from answers import passages
from source_app.crm import Folder

if TYPE_CHECKING:
    from source_app.crm import Entry, Thing
    from world import World

#: The product tells search of a change of access at most once in 5 seconds.
LIMIT_SECONDS = 6
#: A finished indexing refreshes search too, for up to 30 seconds after: waited out, or it would hide a missing refresh.
QUIET_SECONDS = 35


def _by_change_call(world: World, thing: Thing, before: int) -> list[dict[str, Any]]:
    change = {"entity": "container" if isinstance(thing, Folder) else "item", "id": thing.id, "baseVersion": before, "version": thing.shared,
              "add": [{"type": "user", "email": world.org.people["dana"].email}], "remove": []}
    return world.source.client.push("/access/changes", "changes", [change])


def _by_whole_push(world: World, thing: Thing, _before: int) -> list[dict[str, Any]]:
    return world.push.folders(thing) if isinstance(thing, Folder) else world.push.entries(thing)


def _shows(world: World, note: Entry) -> bool:
    return note.code in passages(world.org.people["dana"].search(note.code), world.push.records[note.id])


@pytest.mark.parametrize("give", [_by_change_call, _by_whole_push])
@pytest.mark.parametrize("on_folder", [False, True], ids=["item", "folder"])
def test_somebody_given_access_finds_it_within_seconds(world: World, give: Any, on_folder: bool) -> None:  # noqa: ANN401
    crm = world.crm
    acme = crm.folder("Acme", only=("dana", "omar")) if on_folder else None
    note = crm.entry("note", "Plan", acme) if acme else crm.entry("note", "Plan", only=("dana", "omar"))
    thing = acme or note
    world.push.everything()
    world.answers.compare()
    if not world.install.standin:
        time.sleep(QUIET_SECONDS)
    crm.share(thing, only=("omar",))
    world.push.sharing(thing)
    world.answers.compare()  # at once
    if not world.install.standin:
        time.sleep(LIMIT_SECONDS)  # the refresh for the removal may still be on its way, and would empty what the next search saves
    assert not _shows(world, note)  # from here on Dana's search is answered from what was saved without it
    before = thing.shared
    crm.share(thing, only=("dana", "omar"))
    result = give(world, thing, before)[0]
    given = time.monotonic()
    assert "error" not in result, result
    while not (shown := _shows(world, note)) and time.monotonic() - given < LIMIT_SECONDS:
        time.sleep(0.5)
    waited = time.monotonic() - given
    assert shown, f"Dana was given access {waited:.0f} s ago, and search still does not show it"
    print(f"found after {waited:.1f} s")
    crm.share(thing, only=("omar",))  # and taken away again right after: nothing at the first look
    world.push.sharing(thing)
    world.answers.compare()
