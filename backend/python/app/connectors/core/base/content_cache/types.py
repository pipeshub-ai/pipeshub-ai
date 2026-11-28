"""Shared contracts of the content cache. Every part of the cache imports only these types.

Repo paths are ``bytes`` (raw, as git stores them). Shas are lowercase hex ``str``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Any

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
    # The row cannot answer whether saving would publish: another org holds the external id, or the record is stored
    # under another external id than its path implies (a rename onto another row). Classify then HOLDs the entry, and
    # the full processor decides after the content is cached.
    undecidable: bool = False

    @classmethod
    def from_record(
        cls, record: Any, path: bytes, *, org_id: str | None = None, external_id: str | None = None  # noqa: ANN401
    ) -> StoredRow:
        """The row of a stored ``Record`` as the listing reads it: the same fields the transactional save reads.
        ``org_id`` / ``external_id`` are what this sync expects of the record at ``path``; a different one marks the
        row undecidable."""
        origin = getattr(record, "origin", None)
        delete_source = getattr(record, "delete_source", None)
        stored_org = getattr(record, "org_id", None)
        stored_external = getattr(record, "external_record_id", None)
        return cls(
            record_id=record.id,
            path=path,
            # The revision id is what the processor's save compares, and the one field every read of a record has (the
            # transactional read returns the base record, which carries no file_hash): one definition for both reads.
            sha=getattr(record, "external_revision_id", None),
            status=_value(getattr(record, "indexing_status", None)) or "",
            placeholder=bool(getattr(record, "is_placeholder", False)),
            trashed=bool(getattr(record, "is_deleted", False)),
            delete_source=_value(delete_source),
            origin=str(_value(origin) or ""),
            revision=getattr(record, "external_revision_id", None),
            mime=getattr(record, "mime_type", None),
            name=getattr(record, "record_name", "") or "",
            undecidable=(org_id is not None and stored_org not in (None, org_id))
            or (external_id is not None and stored_external not in (None, external_id)),
        )


def _value(field: Any) -> Any:  # noqa: ANN401
    """An enum member's value, or the plain value."""
    return getattr(field, "value", field)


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
    # What the ledger held committed when ``mem_anon_bytes`` was measured (already taken off it). Admission asks the ledger
    # about ``mem_anon_bytes + mem_committed`` so that the ledger, which takes the live commitments off itself, and the
    # budget agree on one figure of free memory.
    mem_committed: int = 0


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
