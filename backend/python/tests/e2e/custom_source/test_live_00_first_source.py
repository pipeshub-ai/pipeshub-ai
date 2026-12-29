"""Before all others: an org that has people already makes its first source, and they can read at once.

Runs first, in file order. It proves this only on an org that never had a custom source: use a new install for it."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import pytest
from answers import Answers

if TYPE_CHECKING:
    from world import World

SECONDS = 30


@pytest.mark.parametrize("way", ["on the item", "on its folder"])
def test_people_read_the_first_source_within_30_seconds(world: World, way: str) -> None:
    on_folder = way == "on its folder"
    folder = world.crm.folder("Acme", only=("dana",) if on_folder else ("bob",))
    note = world.crm.entry("note", "Plan", folder) if on_folder else world.crm.entry("note", "Plan", only=("dana",))
    world.push.everything()
    started = time.monotonic()
    Answers(world.crm, world.org.people, index_seconds=SECONDS).finds("dana", note)
    took = time.monotonic() - started
    print(f"dana could read after {took:.1f} s")
    assert took <= SECONDS
    world.answers.compare(note)
