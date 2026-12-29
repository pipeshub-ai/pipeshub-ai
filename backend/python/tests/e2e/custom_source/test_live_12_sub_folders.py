"""Scenario 12: folders in three levels, with their own lists or the ones above, and every person at every file."""

from __future__ import annotations

from typing import TYPE_CHECKING

from folders import acme_folders

if TYPE_CHECKING:
    from world import World


def test_everybody_at_every_file(world: World) -> None:
    files = acme_folders(world)
    may_read = {name: {who for who, file in files.items() if name in world.crm.readers(file.id)} for name in ("dana", "omar", "bob")}
    assert may_read == {  # the CRM's own answer first: written out by hand from the scenario
        "dana": {"acme", "legal", "drafts", "proposals"},
        "omar": {"acme", "proposals", "omars"},
        "bob": {"proposals"},
    }
    world.push.everything()
    world.answers.compare(deep=True)
