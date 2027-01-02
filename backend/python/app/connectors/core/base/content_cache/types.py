"""Shared contracts of the content cache. Every part of the cache imports only these types.

Repo paths are ``bytes`` (raw, as git stores them). Shas are lowercase hex ``str``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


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
    # The id of the record stored at this path, when ``RepoIndex.classify`` found one (the full-sync coverage rule notes it
    # kept). Not part of the entry's identity.
    record_id: str | None = field(default=None, compare=False)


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
    reason: str | None = None  # why the record has its status: one stopped by hand is not published again
    role: str | None = None  # a code file's stored fileRole: the save re-indexes a file whose generated outcome it changes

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
            reason=getattr(record, "reason", None),
            role=getattr(record, "file_role", None),
        )


def _value(field: Any) -> Any:  # noqa: ANN401
    """An enum member's value, or the plain value."""
    return getattr(field, "value", field)


class Decision(Enum):
    """Classification of a kept entry against its stored row."""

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


_REPLACEMENT = "\N{REPLACEMENT CHARACTER}".encode()


def storable_path(raw: bytes) -> bytes | None:
    """The stored form of a repository path: the path itself, one form for git and REST. A name that is not valid UTF-8, or
    that holds U+FFFD (the API's stand-in for bytes it could not give back), cannot be told apart from another name or given
    back by the API: it has no stored form (None) and is never created, the same in both modes. A literal ``%XX`` in a valid
    name is just text."""
    if _REPLACEMENT in raw:
        return None
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return raw
