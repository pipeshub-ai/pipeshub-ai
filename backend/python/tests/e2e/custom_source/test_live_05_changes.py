"""Scenario 5: title, text and file change; an item is deleted, then restored."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from source_app.crm import Kind
    from world import World


@pytest.mark.parametrize("kind", ["note", "file"])
def test_new_content_is_found_and_old_content_is_not(kind: Kind, world: World) -> None:
    entry = world.crm.entry(kind, "Plan", only=("dana",))
    world.push.entries(entry)
    world.answers.compare()
    old = world.crm.rewrite(entry)
    world.push.entries(entry)
    world.answers.compare(deep=True)
    world.answers.old_words_are_gone(old, entry)


@pytest.mark.parametrize("kind", ["note", "file"])
def test_deleted_is_gone_and_restored_is_back(kind: Kind, world: World) -> None:
    entry = world.crm.entry(kind, "Plan", only=("dana",))
    world.push.entries(entry)
    world.answers.compare(deep=True)
    before = world.push.item(entry, {"mimeType": "text/plain", "text": "an old message"})
    world.crm.delete(entry)
    world.push.deleted(entry)
    world.answers.compare(deep=True)

    late = world.source.client.push("/items", "items", [before])[0]
    assert late["error"]["code"] == "item_deleted"
    assert late["error"]["details"]["deleteVersion"] == entry.deleted
    world.answers.compare()

    world.crm.restore(entry)
    world.push.restored(entry)
    world.answers.compare(deep=True)


def test_a_delete_that_came_too_early_must_be_sent_again(world: World) -> None:
    """The entry is still readable after it. Only the higher version takes it away."""
    note = world.crm.entry("note", "Plan", only=("dana",))
    early = {"entity": "item", "id": note.id, "version": note.changed - 1}
    world.push.entries(note)
    client = world.source.client
    result = client.push("/delete", "deletes", [early])[0]
    assert (result["error"]["code"], result["error"]["retryable"]) == ("stale_version", False)
    assert result["error"]["details"]["currentVersion"] == note.changed
    world.answers.compare(deep=True)

    assert "error" in client.delete([early], lambda _sent: False)[0], "the CRM still has it: nothing is repeated"
    world.answers.compare()
    world.crm.delete(note)
    assert client.delete([early], lambda _sent: note.gone)[0]["result"] == "applied"
    world.answers.compare(deep=True)


def test_a_delete_from_before_a_restore_must_be_sent_again(world: World) -> None:
    note = world.crm.entry("note", "Plan", only=("dana",))
    world.push.entries(note)
    world.crm.delete(note)
    world.push.deleted(note)
    late = {"entity": "item", "id": note.id, "version": note.deleted}
    world.crm.restore(note)
    note.changed = 1  # as from an old backup: a restore applies even so
    world.push.restored(note)
    result = world.source.client.push("/delete", "deletes", [late])[0]
    assert result["error"]["code"] in ("stale_version", "version_conflict")
    world.answers.compare(deep=True)
    note.gone = True
    assert world.source.client.delete([late], lambda _sent: note.gone)[0]["result"] == "applied"
    world.answers.compare(deep=True)


def test_a_delete_that_arrives_before_the_first_push_counts(world: World) -> None:
    note = world.crm.entry("note", "Plan", only=("dana",))
    late = world.push.item(note, world.push.content(note))
    world.crm.delete(note)
    assert [r["result"] for _ in range(2) for r in world.push.deleted(note)] == ["applied", "unchanged"]
    assert world.source.client.push("/items", "items", [late])[0]["error"]["code"] == "item_deleted"
    world.answers.compare(deep=True)


def test_what_an_update_leaves_out_stays(world: World) -> None:
    """Only a new title: the text, the place and the readers are as before."""
    acme = world.crm.folder("Acme", only=("dana",))
    note = world.crm.entry("note", "Plan", acme, also=("omar",))
    world.push.everything()
    world.answers.compare(note)
    word = world.crm.new_word()
    note.title, note.word, note.changed = note.title.replace(note.word.title(), word.title()), word, world.crm.now()
    result = world.push.client.push("/items", "items", [{"id": note.id, "version": note.changed, "title": note.title}])[0]
    assert (result["content"], "error" in result) == ("applied", False)
    for name in ("dana", "omar"):
        world.answers.finds(name, note)
    world.answers.finds_nothing("bob", note)
