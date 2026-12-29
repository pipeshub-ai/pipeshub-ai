"""Scenario 1: a source, a credential, a folder, a note and a PDF. Dana finds each, wherever she looks."""

from __future__ import annotations

from typing import TYPE_CHECKING

from source_app.export import url
from waiting import indexed

if TYPE_CHECKING:
    from world import World


def test_dana_finds_what_was_pushed(world: World) -> None:
    crm = world.crm
    about = world.source.client.about()
    assert about["state"] == "active", "a new source must take pushes without another step"
    acme = crm.folder("Acme", only=("dana",))
    note, file = crm.entry("note", "Renewal plan", acme), crm.entry("file", "Renewal contract", acme)
    world.push.everything()
    assert indexed(world.source.client, note.id, file.id) == {note.id: "COMPLETED", file.id: "COMPLETED"}
    world.answers.compare(deep=True)


def test_the_answer_in_chat_names_the_right_source_and_link(world: World) -> None:
    note = world.crm.entry("note", "Renewal plan", only=("dana",))
    world.push.entries(note)
    world.answers.learn("dana", note)
    answer = world.org.people["dana"].ask(f"What is the shipping code of {note.word}?")
    assert note.code in answer.said.lower()
    assert world.answers.records[note.id] in answer.said, "the answer does not name the record it came from"
    assert url(note) in answer.said, "the source has no link back to the CRM"
