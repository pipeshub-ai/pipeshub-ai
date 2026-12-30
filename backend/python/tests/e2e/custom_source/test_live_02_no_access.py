"""Scenario 2: Bob may not read it. Nothing anywhere, and no hint that it exists."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from world import World


def test_bob_gets_nothing_and_no_hint(world: World) -> None:
    acme = world.crm.folder("Acme", only=("dana",))
    note = world.crm.entry("note", "Renewal plan", acme)
    file = world.crm.entry("file", "Renewal contract", acme)
    world.push.everything()
    world.answers.compare(note, file, deep=True)


def test_bob_sees_the_same_as_for_something_that_was_never_there(world: World) -> None:
    """The whole answer to an exact title is the same as to a title nobody ever used."""
    note = world.crm.entry("note", "Renewal plan", only=("dana",))
    world.push.entries(note)
    world.answers.learn("dana", note)
    bob, never = world.org.people["bob"], f"Renewal plan {world.crm.new_word().title()}"
    for ask in (bob.search, lambda q: bob.search(q, api=True)):
        real, control = ask(note.title), ask(never)
        assert (real.status, _hits(real.text)) == (control.status, _hits(control.text))


def _hits(text: str) -> tuple[int, int]:
    """How many records and passages an answer holds."""
    return text.count('"recordId"'), text.count('"webUrl"')
