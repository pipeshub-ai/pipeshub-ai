
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.connectors.core.base.content_cache import layout
from app.connectors.core.base.content_cache.types import (
    RepoKey,
    storable_path,
)

if TYPE_CHECKING:
    from pathlib import Path

KEY = RepoKey("o1", "c1", "r1")


def test_one_stored_form_of_a_path() -> None:
    """M1: a valid name is stored as it is (a literal ``%XX`` is text, as REST has it); a name with no stored form (not UTF-8, or
    holding U+FFFD, which is what the API shows for bytes it lost) is None in both modes."""
    assert storable_path(b"docs/My%20File.md") == b"docs/My%20File.md"
    assert storable_path("naïve/日本.py".encode()) == "naïve/日本.py".encode()
    assert storable_path(b"a%FF") == b"a%FF"
    assert storable_path(b"bad\xff.txt") is None
    assert storable_path("x\ufffd".encode()) is None


def test_layout_paths(tmp_path: Path) -> None:
    assert layout.listing_dir(tmp_path, KEY) == tmp_path / "o1/c1/r1/listing"
    assert layout.listing_version(tmp_path, KEY, "abc") == tmp_path / "o1/c1/r1/listing/v.abc"
    assert layout.listing_pointer(tmp_path, KEY).name == "listing.current"
    assert layout.content_dir(tmp_path, KEY) == tmp_path / "o1/c1/r1/content.git"
    assert layout.staging_dir(tmp_path, KEY, "u1") == tmp_path / "o1/c1/r1/staging/u1"
    assert layout.owner_file(tmp_path).name == "owner.json"
    t = layout.tombstone(tmp_path, "o1", "c1")
    assert t == tmp_path / "o1/.tombstones/c1"
    assert not t.is_relative_to(layout.connector_dir(tmp_path, "o1", "c1"))


@pytest.mark.parametrize("bad", ["", "..", ".", "a/b", "../x", ".hidden", "a\0b", "x" * 200, "a b"])
def test_layout_refuses_unsafe_ids(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ValueError):
        layout.repo_dir(tmp_path, RepoKey("o1", "c1", bad))
    with pytest.raises(ValueError):
        layout.tombstone(tmp_path, bad, "c1")
