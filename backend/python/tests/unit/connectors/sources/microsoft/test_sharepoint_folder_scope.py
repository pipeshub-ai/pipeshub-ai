"""The walk up a SharePoint library's folders that places an item for the folder filter (``FolderPlaces``).

An item is placed by its parents' ids: the folders the run listed, then the stored folder records of the same
library, then one read of a folder known to neither, kept for the run with its failure. The walk stops at an
excluded folder, ends a cycle or a chain deeper than any path, and raises when the store cannot be read. Values
are compared in one letter case.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from app.config.constants.arangodb import MimeTypes
from app.connectors.core.registry.folder_id_scope import (
    Ancestry,
    FolderIdScope,
    ScopeOutcome,
)
from app.connectors.sources.microsoft.sharepoint_online.folder_scope import (
    FolderPlaces,
    folder_value,
    match_key,
    matched_as_placed,
)

LOG = logging.getLogger("test.sharepoint.folder_scope")


def stored_folder(external_id: str, drive: str, parent: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        external_record_id=external_id, external_record_group_id=drive, parent_external_record_id=parent,
        mime_type=MimeTypes.FOLDER.value, is_placeholder=False, record_type=SimpleNamespace(value="FILE"),
        id=f"rec-{external_id}",
    )


def drive_item(item_id: str, parent: str | None, *, is_folder: bool = False, path: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=item_id, parent_reference=SimpleNamespace(id=parent, path=path) if parent else None,
        folder=SimpleNamespace(child_count=1) if is_folder else None, root=None, deleted=None, package=None,
        name=item_id,
    )


def excluding(drive: str, item_id: str) -> FolderIdScope:
    return matched_as_placed(FolderIdScope(frozenset({folder_value(drive, item_id)}), exclude=True))


async def no_record(external_id: str) -> None:
    return None


async def test_two_libraries_with_the_same_folder_id_are_told_apart() -> None:
    """Library A excludes its folder 'f'; library B has an item 'f' too, which the store answers for the id. A's
    content under 'f' is left out by the excluded value, B's stays in scope by its stored record, with no read."""
    a, b = "b!libraryA", "b!libraryB"
    records = {"f": stored_folder("f", b, f"{b}:root:rootB")}
    reads: list[tuple[str, str]] = []

    async def lookup(external_id: str) -> Any:  # noqa: ANN401
        return records.get(external_id)

    async def fetch(drive: str, item_id: str) -> Any:  # noqa: ANN401
        reads.append((drive, item_id))
        return None

    scope = excluding(a, "f")
    places = FolderPlaces(lookup, fetch, LOG, scope.folder_ids)
    places.know_root(a, "rootA")
    places.know_root(b, "rootB")

    assert scope.outcome(await places.place_item(a, drive_item("a1", "f"))) is ScopeOutcome.SKIP
    assert scope.outcome(await places.place_item(b, drive_item("b1", "f"))) is ScopeOutcome.KEEP
    assert reads == []


async def test_a_stored_folder_of_the_other_library_is_not_trusted() -> None:
    """Item ids are unique within a library only: the store answers library B's record for A's folder id, so A's
    folder is read at the source instead of placed by B's stored parents."""
    a, b = "b!libraryA", "b!libraryB"
    records = {"g": stored_folder("g", b, f"{b}:root:rootB")}
    reads: list[tuple[str, str]] = []

    async def lookup(external_id: str) -> Any:  # noqa: ANN401
        return records.get(external_id)

    async def fetch(drive: str, item_id: str) -> Any:  # noqa: ANN401
        reads.append((drive, item_id))
        return drive_item("g", "e", is_folder=True)

    scope = excluding(a, "e")
    places = FolderPlaces(lookup, fetch, LOG, scope.folder_ids)
    places.know_root(a, "rootA")

    assert scope.outcome(await places.place_item(a, drive_item("a1", "g"))) is ScopeOutcome.SKIP
    assert reads == [(a, "g")]


async def test_a_deep_chain_is_in_scope_and_one_deeper_than_any_path_is_unknown() -> None:
    drive = "b!deep"
    chain = {f"d{i}": f"d{i - 1}" if i else "root" for i in range(500)}
    reads: list[str] = []

    async def fetch(drive_id: str, item_id: str) -> Any:  # noqa: ANN401
        reads.append(item_id)
        return drive_item(item_id, chain[item_id], is_folder=True)

    scope = excluding(drive, "elsewhere")
    places = FolderPlaces(no_record, fetch, LOG, scope.folder_ids)
    places.know_root(drive, "root")

    assert scope.outcome(await places.place_item(drive, drive_item("f1", "d299"))) is ScopeOutcome.KEEP
    assert len(reads) == 300
    assert scope.outcome(await places.place_item(drive, drive_item("f2", "d299"))) is ScopeOutcome.KEEP
    assert len(reads) == 300, "each folder is read once in a run"
    assert scope.outcome(await places.place_item(drive, drive_item("f3", "d499"))) is ScopeOutcome.UNKNOWN
    # d499 to d300 are read (200); the walk stops at 400 folders, before the ones already read.
    assert len(reads) == 500


async def test_a_parent_read_that_fails_is_unknown_and_kept_for_the_run() -> None:
    drive = "b!fail"
    reads: list[str] = []

    async def fetch(drive_id: str, item_id: str) -> Any:  # noqa: ANN401
        reads.append(item_id)
        raise RuntimeError("throttled")

    scope = excluding(drive, "x")
    places = FolderPlaces(no_record, fetch, LOG, scope.folder_ids)
    places.know_root(drive, "root")

    for name in ("a", "b", "c"):
        assert scope.outcome(await places.place_item(drive, drive_item(name, "p"))) is ScopeOutcome.UNKNOWN
    assert reads == ["p"]


async def test_a_store_that_cannot_be_read_raises_rather_than_reads_the_source() -> None:
    drive = "b!store"

    async def lookup(external_id: str) -> Any:  # noqa: ANN401
        raise ConnectionError("graph store down")

    async def fetch(drive_id: str, item_id: str) -> Any:  # noqa: ANN401
        raise AssertionError("the source is not read while the store is down")

    places = FolderPlaces(lookup, fetch, LOG, excluding(drive, "x").folder_ids)
    places.know_root(drive, "root")

    with pytest.raises(ConnectionError):
        await places.place_item(drive, drive_item("a", "p"))


async def test_values_are_placed_in_one_letter_case() -> None:
    async def fetch(drive: str, item_id: str) -> None:
        raise AssertionError("the parents are known")

    places = FolderPlaces(no_record, fetch, LOG, frozenset({"b!Lib:Folder"}))
    places.know_root("b!Lib", "Root")

    place = await places.place_item("b!Lib", drive_item("Folder", "Root", is_folder=True))

    assert place == Ancestry("b!lib:folder", (), False)
    assert match_key("b!Lib:Folder") in places.excluded


def test_a_scope_matched_as_placed_names_the_same_folders_in_one_case() -> None:
    typed = FolderIdScope(frozenset({"b!Lib:Folder", "b!lib:FOLDER", "b!Other:A"}), exclude=True)

    matched = matched_as_placed(typed)

    assert matched.folder_ids == frozenset({"b!lib:folder", "b!other:a"})
    assert matched.exclude is True
    assert matched.key() == matched_as_placed(FolderIdScope(frozenset({"B!LIB:FOLDER", "b!other:a"}), exclude=True)).key()


async def test_a_stored_placeholder_folder_is_read_at_the_source_not_placed_by_its_stored_parent() -> None:
    """A placeholder stands in for a folder not yet written as it is: its stored parent may be stale. Here it names
    the excluded folder, while the source has the folder at the root, so the item under it stays in scope."""
    drive = "b!holder"
    placeholder = stored_folder("p", drive, "x")
    placeholder.is_placeholder = True
    reads: list[str] = []

    async def lookup(external_id: str) -> Any:  # noqa: ANN401
        return placeholder if external_id == "p" else None

    async def fetch(drive_id: str, item_id: str) -> Any:  # noqa: ANN401
        reads.append(item_id)
        return drive_item(item_id, "root", is_folder=True)

    scope = excluding(drive, "x")
    places = FolderPlaces(lookup, fetch, LOG, scope.folder_ids)
    places.know_root(drive, "root")

    assert scope.outcome(await places.place_item(drive, drive_item("a", "p"))) is ScopeOutcome.KEEP
    assert reads == ["p"]
