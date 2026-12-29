"""Scenario 17: a PDF and a Word file by signed link. The text inside is found, and the same bytes come back.

A file that cannot be indexed gets no link, and the answer says which ending was refused."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from source_app.export import file_of
from waiting import indexed

if TYPE_CHECKING:
    from world import World


@pytest.mark.parametrize("file_type", ["pdf", "docx"])
def test_a_file_by_signed_link(file_type: str, world: World) -> None:
    if world.crm.files_as_notes:
        pytest.fail("This scenario is about files: run it without --files-as-notes")
    acme = world.crm.folder("Acme", only=("dana",))
    file = world.crm.entry("file", "Contract", acme, file_type=file_type)
    world.push.everything()
    assert indexed(world.source.client, file.id) == {file.id: "COMPLETED"}
    world.answers.compare(deep=True)  # a download must be the file, byte for byte
    first = world.push.content(file)
    assert world.source.client.push("/items", "items", [world.push.item(file, first)])[0]["content"] == "unchanged"

    old = world.crm.rewrite(file)
    world.push.entries(file)
    world.answers.compare(deep=True)
    world.answers.old_words_are_gone(old, file)

    before = file_of(file)
    world.crm.delete(file)
    world.push.deleted(file)
    world.answers.compare(deep=True)
    world.crm.restore(file)
    world.push.restored(file)
    world.answers.compare(deep=True)
    assert world.org.people["dana"].download(world.push.records[file.id]).data == before


@pytest.mark.parametrize(("name", "ending"), [("Photo.heic", ".heic"), ("Photo.HEIF", ".heif"), ("Setup.exe", ".exe")])
def test_a_file_that_cannot_be_indexed_is_refused_by_its_ending(name: str, ending: str, world: World) -> None:
    refused = world.source.client.upload("photo", name, b"not to be sent")
    assert "url" not in refused and "contentRef" not in refused, refused
    assert refused["error"]["code"] == "type_not_allowed" and refused["error"]["retryable"] is False, refused
    fields = {e["field"]: e["message"] for e in refused["error"]["fieldErrors"]}
    assert set(fields) == {"fileName"} and ending in fields["fileName"], refused
