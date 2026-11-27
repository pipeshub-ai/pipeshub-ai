"""Shared contracts of the content cache. Every part of the cache imports only these types.

Repo paths are ``bytes`` (raw, as git stores them). Shas are lowercase hex ``str``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

_PERCENT_HEX = re.compile(rb"%[0-9A-Fa-f]{2}")


@dataclass(frozen=True, slots=True)
class RepoKey:
    """One repository of one connector of one org (``str(...)`` of the internal group id)."""

    org_id: str
    connector_id: str
    repo_id: str


@dataclass(frozen=True, slots=True)
class KeptEntry:
    """A listed blob or symlink that survives the path policy. ``mode`` is 0o100644, 0o100755 or 0o120000."""

    path: bytes
    sha: str
    mode: int


@dataclass(frozen=True, slots=True)
class StoredRow:
    """The stored record fields the classifier needs (the same shape on every graph store)."""

    record_id: str
    path: bytes
    sha: str | None
    status: str
    placeholder: bool
    trashed: bool
    delete_source: str | None
    origin: str
    revision: str | None
    mime: str | None
    name: str


class Decision(Enum):
    """Classification of a kept entry against its stored row (D1)."""

    PERSIST_NOW = "persist_now"
    HOLD = "hold"
    SKIP_UNCHANGED = "skip_unchanged"
    PRUNE = "prune"


@dataclass(frozen=True, slots=True)
class HeldBlob:
    path: bytes
    sha: str
    size_est: int | None
    chunk: int | None


class ContentSource(Enum):
    GIT = "git"
    API = "api"


@dataclass(frozen=True, slots=True)
class Budget:
    """Measured resources for one fetch."""

    disk_bytes: int
    mem_anon_bytes: int
    mem_cache_bytes: int
    inodes: int


class StopReason(Enum):
    EVENT = "event"
    TOMBSTONE = "tombstone"
    DELETING = "deleting"
    DEADLINE = "deadline"


def encode_component(component: bytes) -> bytes:
    """One path component to its stored form (injective, see ``decode_component``).

    A component stays as is iff it is valid UTF-8 and has no ``%XX`` substring. Otherwise every ``%`` becomes
    ``%25`` and every invalid byte becomes ``%XX`` (uppercase).
    """
    if not _PERCENT_HEX.search(component):
        try:
            component.decode("utf-8")
            return component
        except UnicodeDecodeError:
            pass
    out = bytearray()
    pos = 0
    while pos < len(component):
        step = _utf8_len(component, pos)
        if step == 0:
            byte = component[pos]
            out += b"%25" if byte == 0x25 else b"%%%02X" % byte
            step = 1
        else:
            out += component[pos : pos + step]
        pos += step
    return bytes(out)


def _utf8_len(data: bytes, pos: int) -> int:
    """Length of the valid UTF-8 character at ``pos``, or 0 when the byte is invalid (``%`` counts as invalid)."""
    if data[pos] == 0x25:
        return 0
    for n in (1, 2, 3, 4):
        try:
            data[pos : pos + n].decode("utf-8")
        except UnicodeDecodeError:
            continue
        if len(data[pos : pos + n]) == n:
            return n
    return 0


def decode_component(component: bytes) -> bytes:
    """Inverse of ``encode_component``: a component with a ``%XX`` is decoded, any other is literal."""
    if not _PERCENT_HEX.search(component):
        return component
    return re.sub(
        rb"%([0-9A-Fa-f]{2})", lambda m: bytes([int(m.group(1), 16)]), component
    )


def encode_path(path: bytes) -> bytes:
    return b"/".join(encode_component(c) for c in path.split(b"/"))


def decode_path(path: bytes) -> bytes:
    return b"/".join(decode_component(c) for c in path.split(b"/"))
