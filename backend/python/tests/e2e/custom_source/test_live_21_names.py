"""Scenario 21: search by name (`/search/entities`) knows folders and titles. It names them to their readers only, and after
a delete to nobody."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from world import World


def test_names_are_shown_to_readers_only_and_to_nobody_after_a_delete(world: World) -> None:
    crm, answers = world.crm, world.answers
    acme = crm.folder("Acme", only=("dana",))
    inner = crm.folder("Inner", acme)
    note = crm.entry("note", "Plan", inner)
    world.push.everything()
    answers.learn("dana", note)
    dana, end = world.org.people["dana"], time.monotonic() + answers.index_seconds
    for thing in (acme, inner, note):  # until she is shown the names, "nobody is" would prove nothing
        while thing.word not in dana.names(thing.title).text.lower():
            assert time.monotonic() < end, f"dana was never shown {thing.title}"
            time.sleep(answers.step)

    second = world.install.second
    strangers = [*(p for n, p in world.org.people.items() if n != "dana"), world.org.admin, *second.people.values(), second.admin]
    words = {thing.word for thing in (acme, inner, note)}

    def shown(people: list) -> list[str]:
        return [f"{p.email}: {word}" for p in people for word in words if word in p.names(word).text.lower()]

    assert not shown(strangers)
    crm.delete_folder(acme)
    world.push.deleted(acme)
    assert not shown([dana, *strangers])
    time.sleep(answers.step * 15)  # what cleans up after the delete must not bring one back
    assert not shown([dana, *strangers])
