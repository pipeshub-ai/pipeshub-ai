
from __future__ import annotations

import random
from typing import TYPE_CHECKING

import pytest

from app.connectors.core.base.content_cache import layout
from app.connectors.core.base.content_cache.types import (
    RepoKey,
    decode_component,
    decode_path,
    encode_component,
    encode_path,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

KEY = RepoKey("o1", "c1", "r1")


def test_encoding_named_cases() -> None:
    assert encode_component(b"a%FF") != encode_component(b"a\xff")
    assert encode_component(b"a\xff") == b"a%FF"
    assert encode_component(b"a%FF") == b"a%25FF"
    assert encode_component(b"file%20name.txt") == b"file%2520name.txt"
    assert encode_component(b"plain") == b"plain"
    assert encode_component(b"100%") == b"100%"
    assert encode_component("é".encode()) == "é".encode()
    assert encode_component(b"a%\xff") == b"a%25%FF"
    assert encode_path(b"p%41/\xff") == b"p%2541/%FF"


ALPHABET = [b"%", b"4", b"1", b"F", b"f", b"a", b"/", "é".encode(), "日".encode(), b"\xff", b"\xc3", b"\x80", b" ", b"\n"]


def _paths(seed: int, n: int = 12000) -> Iterator[bytes]:
    rng = random.Random(seed)
    for _ in range(n):
        yield b"".join(rng.choice(ALPHABET) for _ in range(rng.randint(1, 9))).strip(b"/") or b"x"


@pytest.mark.parametrize("seed", [4242, 90210, 777001])
def test_component_encoding_generator(seed) -> None:
    seen: dict[bytes, bytes] = {}
    folders: dict[bytes, bytes] = {}
    for raw in _paths(seed):
        parts = [c for c in raw.split(b"/") if c]
        if not parts:
            continue
        joined = b"/".join(parts)
        enc = encode_path(joined)
        assert decode_path(enc) == joined  # round trip
        assert seen.setdefault(enc, joined) == joined  # injective: no two raw paths share a stored form
        enc_parts = enc.split(b"/")
        assert len(enc_parts) == len(parts)
        # prefix consistency: the encoded parent is the encoding of the raw parent
        for i in range(1, len(parts)):
            assert b"/".join(enc_parts[:i]) == encode_path(b"/".join(parts[:i]))
        folders[b"/".join(parts)] = enc
    assert len(seen) > 1000


def test_decode_literal_component_untouched() -> None:
    assert decode_component(b"100%") == b"100%"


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
