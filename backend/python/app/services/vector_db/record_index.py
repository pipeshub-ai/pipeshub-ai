"""The record index: one document per record, holding its typed attributes and the
scope fields that say who may read it. See ``docs/record-index.md``.

The graph stays the source of truth. The index is a projection of it that can be
rebuilt at any time, stamped with each record's version so a reader can tell a
current document from a stale one. Filters and counts run here instead of a
graph scan once the backend declares it can do them exactly; a backend that
cannot returns no index (``IVectorDBService.record_index``) and queries keep the
graph path.

A document carries three attribute arrays:

* ``attr_kw``: ``"key=value"`` keywords, one per value of a keyword attribute;
* ``attr_num`` / ``attr_date``: ``{"k": key, "v": number}`` objects (dates as epoch
  ms), matched per element so ``k`` and ``v`` of one element go together.

Its access fields are the scope fields every vector point carries
(``connectorIds``, ``recordGroupIds``, ``rootRecordGroupIds`` and the stamp of
``app.services.permissions.scope_fields``), so the same ``ScopeFilter`` decides
who reads a record here and in search.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol

from app.services.permissions.scope_fields import SCOPE_KEYS, ScopeFields
from app.services.vector_db import scope_expr as sx
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    RECORD_GROUP_IDS_FIELD,
    ROOT_RECORD_GROUP_IDS_FIELD,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from app.services.vector_db.filters import ScopeFilter

#: Bumped when a document's shape changes: an index of an older version is rebuilt, never read.
RECORD_INDEX_SCHEMA_VERSION = 1
RECORD_INDEX_COLLECTION = f"record_index_v{RECORD_INDEX_SCHEMA_VERSION}"

ORG_FIELD = "orgId"
RECORD_ID_FIELD = "recordId"
RECORD_VERSION_FIELD = "recordVersion"
SCHEMA_VERSION_FIELD = "schemaVersion"
CONNECTOR_NAME_FIELD = "connectorName"
RECORD_TYPE_FIELD = "recordType"
ATTR_KW_FIELD = "attr_kw"
ATTR_NUM_FIELD = "attr_num"
ATTR_DATE_FIELD = "attr_date"
ELEMENT_KEY = "k"
ELEMENT_VALUE = "v"
KW_SEPARATOR = "="


#: The scope part of a document: what the scope rewrite, back-fill and sweep write, under ``scopeFence``. The membership fields belong to it
#: because a ``container`` stamp is read through them. Every other field is the attribute part, which those jobs never write.
SCOPE_PART_KEYS = (*SCOPE_KEYS, CONNECTOR_IDS_FIELD, RECORD_GROUP_IDS_FIELD, ROOT_RECORD_GROUP_IDS_FIELD)


def kw_term(key: str, value: str) -> str:
    """The keyword a document holds for one value of a keyword attribute."""
    return f"{key}{KW_SEPARATOR}{value}"


@dataclass(frozen=True)
class RecordIndexCapabilities:
    """What a backend's record index answers exactly. A query that needs a missing
    capability runs on the graph instead; nothing is approximated silently."""

    exact_count: bool = False
    facets: bool = False
    nested_range: bool = False
    substring: bool = False


@dataclass(frozen=True)
class KeywordIn:
    """The record holds ``key=v`` for any ``v`` of ``values``."""

    key: str
    values: tuple[str, ...]


@dataclass(frozen=True)
class NumberRange:
    """One ``attr_num`` element with ``k == key`` and ``gte <= v <= lte`` (None: open)."""

    key: str
    gte: float | None = None
    lte: float | None = None


@dataclass(frozen=True)
class DateRange:
    """One ``attr_date`` element with ``k == key`` and ``gte <= v <= lte``, epoch ms."""

    key: str
    gte: int | None = None
    lte: int | None = None


@dataclass(frozen=True)
class AllOf:
    parts: tuple[IndexCondition, ...]


@dataclass(frozen=True)
class AnyOf:
    parts: tuple[IndexCondition, ...]


@dataclass(frozen=True)
class NoneOf:
    """None of ``parts`` holds. A record without the attribute holds none of them."""

    parts: tuple[IndexCondition, ...]


IndexCondition = KeywordIn | NumberRange | DateRange | AllOf | AnyOf | NoneOf


class ScopeArm(str, Enum):
    """Which of the scope's sets a query reads (`scope_expr`: the three sets partition every document).

    ``admitted``: the documents a trusted stamp admits, the only set a caller may count as readable by itself. ``undecided``: the
    documents no stamp decides, which only the graph may admit. ``candidates``: the two together, one query for both tiers."""

    ADMITTED = "admitted"
    UNDECIDED = "undecided"
    CANDIDATES = "candidates"


@dataclass(frozen=True)
class RecordIndexQuery:
    """Records of ``org_id`` matching ``where`` (None: every record) in ``arm`` of ``scope``.

    ``scope`` is required: a query with no viewer is refused rather than run unfiltered. Its ``defer`` is
    always cleared: a deferring scope admits every point its stamps do not decide and leaves them to a search's
    own permission arms, which no query of this index has. The undecided documents are asked for by ``arm``."""

    org_id: str
    scope: ScopeFilter
    where: IndexCondition | None = None
    connector_ids: tuple[str, ...] = ()
    arm: ScopeArm = ScopeArm.ADMITTED

    def __post_init__(self) -> None:
        if self.scope.defer:
            object.__setattr__(self, "scope", replace(self.scope, defer=False))

    def scope_tree(self) -> sx.Node:
        if self.arm is ScopeArm.UNDECIDED:
            return sx.undecided(self.scope)
        if self.arm is ScopeArm.CANDIDATES:
            return sx.candidates(self.scope)
        return sx.stamp_admits(self.scope)


class TooManyMatches(RuntimeError):
    """A listing would pass its limit; the caller takes another path (graph admission, `deadline`), never a part of the list."""


@dataclass
class WriteOutcome:
    """Whether a write finished. ``completed`` False means the store accepted it but
    may still be applying it (a wait timeout): the writer must not record the new
    versions as indexed, and readers may see old and new documents mixed until it
    finishes."""

    completed: bool
    written: int = 0
    status: str = ""
    #: The record ids an `upsert` inserted (absent before it, and not inserted first by another writer).
    inserted: frozenset[str] = frozenset()
    #: The token an `upsert` stored with the documents it inserted, which `write_scope(..., insert_id=)` matches.
    insert_id: str = ""


@dataclass(frozen=True)
class FacetCount:
    value: str
    count: int


@dataclass
class RecordIndexDocument:
    """One record's document. ``access`` is the scope payload (see the module docstring)."""

    org_id: str
    record_id: str
    record_version: int
    connector_id: str
    connector_name: str
    record_type: str
    attr_kw: list[str] = field(default_factory=list)
    attr_num: list[dict[str, Any]] = field(default_factory=list)
    attr_date: list[dict[str, Any]] = field(default_factory=list)
    access: dict[str, Any] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        return {
            ORG_FIELD: self.org_id, RECORD_ID_FIELD: self.record_id, RECORD_VERSION_FIELD: self.record_version,
            SCHEMA_VERSION_FIELD: RECORD_INDEX_SCHEMA_VERSION, CONNECTOR_NAME_FIELD: self.connector_name,
            RECORD_TYPE_FIELD: self.record_type, ATTR_KW_FIELD: list(self.attr_kw),
            ATTR_NUM_FIELD: list(self.attr_num), ATTR_DATE_FIELD: list(self.attr_date), **self.access,
        }


class RecordIndex(ABC):
    """A backend's record index. Every read takes a ``ScopeFilter``; there is no unscoped read."""

    @abstractmethod
    def capabilities(self) -> RecordIndexCapabilities:
        raise NotImplementedError

    @abstractmethod
    async def ensure_collection(self) -> None:
        """Create the collection and its payload indexes when missing; idempotent."""
        raise NotImplementedError

    @abstractmethod
    async def exists(self) -> bool:
        """Whether the collection was ever made: an index nobody built holds no document to stamp."""
        raise NotImplementedError

    @abstractmethod
    async def upsert(self, documents: Sequence[RecordIndexDocument], *, fence: int) -> WriteOutcome:
        """A document that is absent is inserted whole, with ``scopeFence`` = ``fence`` (a time in microseconds taken before the graph read its
        scope part was computed from). One that is present takes the attribute part only: its scope part belongs to the scope rewrite,
        back-fill and sweep. The outcome's ``inserted`` names the documents this call inserted: one another writer inserted first is not
        among them."""
        raise NotImplementedError

    @abstractmethod
    async def write_scope(self, org_id: str, payloads: Mapping[str, Mapping[str, Any]], *, fence: int | None,
                          insert_id: str | None = None, unchanged: Mapping[str, Mapping[str, Any]] | None = None) -> WriteOutcome:
        """The scope part (``SCOPE_PART_KEYS``) of these records' documents, by record id, only where the stored ``scopeFence`` is below
        ``fence``; the stored fence becomes ``fence``. ``fence`` None writes whatever fence is stored and leaves it (the stale marker). A record
        with no document gets none. ``insert_id`` (an `upsert`'s ``WriteOutcome.insert_id``) also requires the document to be that call's
        insert, in the same conditional write: one deleted and inserted again by another writer since is left alone. ``unchanged`` (a
        `read_scope` answer) requires each document to still carry the ``scopeFence`` and ``insertId`` it had in that read, an absent one
        matching absent: a document written or inserted again since is left to that writer."""
        raise NotImplementedError

    @abstractmethod
    async def read_scope(self, org_id: str, record_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """The scope part, ``scopeFence`` and ``insertId`` of these records' documents of ``org_id``; a record with no document is absent."""
        raise NotImplementedError

    @abstractmethod
    async def unstamped_ids(self, org_id: str, connector_id: str, *, version: int, generation: int, limit: int) -> list[str]:
        """Up to ``limit`` records of the connector whose document carries no stamp of this field version and scope generation (never
        stamped, the stale marker, an older version or generation): what the sweep stamps. A ``legacy`` stamp of the current version is a
        decision (the record is refused) and is not listed."""
        raise NotImplementedError

    @abstractmethod
    async def record_ids(self, query: RecordIndexQuery, *, limit: int) -> list[str]:
        """The ids of the matching records in the query's arm, every one of them: `TooManyMatches` past ``limit``, never a cut list."""
        raise NotImplementedError

    @abstractmethod
    async def delete(self, org_id: str, record_ids: Sequence[str]) -> WriteOutcome:
        raise NotImplementedError

    @abstractmethod
    async def delete_org(self, org_id: str) -> WriteOutcome:
        """Every document of ``org_id``, for the org's erase. An index whose collection was never made holds none."""
        raise NotImplementedError

    @abstractmethod
    async def count_org(self, org_id: str) -> int:
        """How many documents of ``org_id`` the index holds, whoever may read them: the erase's residual check."""
        raise NotImplementedError

    @abstractmethod
    async def count(self, query: RecordIndexQuery) -> int:
        """The exact number of matching records the scope admits."""
        raise NotImplementedError

    @abstractmethod
    async def facet(self, query: RecordIndexQuery, key: str, values: Sequence[str]) -> list[FacetCount]:
        """Exact counts of ``key=value`` for each of ``values`` among the matches (one exact count per value,
        never an approximate facet)."""
        raise NotImplementedError

    @abstractmethod
    async def versions(self, org_id: str, record_ids: Sequence[str]) -> dict[str, int]:
        """The record version each document was written at; a record with no document is absent."""
        raise NotImplementedError


# Document v2: written by the record-index projector only, into its own collection. ---------------------------------

#: The collection of document v2. Nothing writes the v1 collection once the projector runs.
RECORD_INDEX_V2_COLLECTION = "record_index_v2"
RECORD_INDEX_V2_SCHEMA_VERSION = 2
#: A hard delete's fence. Absolute: a fence of any later projection epoch stays below it, so nothing written after a
#: delete can bring the document back.
MAX_FENCE = 2**63 - 1
_ATTR_REV_BITS = 32

#: Written when a document is inserted. A write for another connector inserts the document again (see ``IndexWriterV2``).
IDENTITY_FIELDS = (ORG_FIELD, RECORD_ID_FIELD, "connectorId")
FENCE_FIELD = "fence"
DOC_HASH_FIELD = "doc_hash"
TOMBSTONE_FIELD = "tombstone"
DELETED_AT_FIELD = "deletedAt"
#: The attribute part: every attribute write sets all of them (an absent value as null or empty), so a value the graph
#: cleared is cleared here too, and touches nothing else. Every other field of a document is its scope part, written only
#: on insert and by the scope writers, which keeps a field a newer release added when an older one writes attributes.
ATTRIBUTE_PART_FIELDS = (
    FENCE_FIELD, "attrRev", "projEpoch", SCHEMA_VERSION_FIELD, "slotGen", DOC_HASH_FIELD,
    RECORD_TYPE_FIELD, "recordGroupId",
    ATTR_KW_FIELD, ATTR_NUM_FIELD, ATTR_DATE_FIELD,
    "attr_present", "attr_unknown", "attr_draft", "attr_extracted", "attr_corrected",
    "ctx_kw", "conv_kw", "virtualRecordId", "textIndexed",
    TOMBSTONE_FIELD, DELETED_AT_FIELD,
)


def fence_of(proj_epoch: int, attr_rev: int) -> int:
    """The attribute fence of a projection: a later projection epoch wins over any revision of an earlier one."""
    if not 0 <= attr_rev < 1 << _ATTR_REV_BITS or not 0 <= proj_epoch < (MAX_FENCE >> _ATTR_REV_BITS):
        raise ValueError("projection epoch or attribute revision out of range")
    return (proj_epoch << _ATTR_REV_BITS) | attr_rev


def empty_attribute_part() -> dict[str, Any]:
    return dict.fromkeys(ATTRIBUTE_PART_FIELDS)


@dataclass(frozen=True)
class IndexDocumentV2:
    """One record's attribute part, built by the projector. ``attributes`` holds exactly ``ATTRIBUTE_PART_FIELDS``."""

    org_id: str
    record_id: str
    connector_id: str
    attributes: Mapping[str, Any]

    def __post_init__(self) -> None:
        if set(self.attributes) != set(ATTRIBUTE_PART_FIELDS):
            raise ValueError("an attribute part holds exactly the attribute fields")

    @property
    def fence(self) -> int:
        return int(self.attributes[FENCE_FIELD])

    @property
    def doc_hash(self) -> str:
        return str(self.attributes[DOC_HASH_FIELD])

    def identity(self) -> dict[str, Any]:
        return {ORG_FIELD: self.org_id, RECORD_ID_FIELD: self.record_id, "connectorId": self.connector_id}


def latest_per_record(docs: Iterable[IndexDocumentV2]) -> list[IndexDocumentV2]:
    """One document per ``(org, record)``, the one with the highest fence, in ``(org, record)`` order. A writer writes each
    record once per call, so every id lands in exactly one of ``FencedWriteOutcome``'s sets, and one statement never
    updates a row twice."""
    best: dict[tuple[str, str], IndexDocumentV2] = {}
    for d in docs:
        key = (d.org_id, d.record_id)
        if (seen := best.get(key)) is None or d.fence > seen.fence:
            best[key] = d
    return [best[k] for k in sorted(best)]


class InsertScope(Protocol):
    """The scope part of documents inserted now, by record id. An id it leaves out is not inserted."""

    async def __call__(self, org_id: str, connector_id: str,
                       record_ids: Sequence[str]) -> Mapping[str, Mapping[str, Any]]: ...


async def stale_marker_scope(org_id: str, connector_id: str,
                             record_ids: Sequence[str]) -> Mapping[str, Mapping[str, Any]]:
    """The scope part of documents no scope job has stamped: the stale marker, which admits nothing by stamp, so a
    stamp-trusting read never sees them until a scope writer stamps them."""
    marker = ScopeFields.stale().to_payload()
    return {rid: dict(marker) for rid in record_ids}


@dataclass
class FencedWriteOutcome:
    """Every id of a call lands in exactly one of ``written``, ``superseded`` and ``unproven``.

    ``superseded``: the store holds this fence or a later one already (an equal fence with an equal hash, or with
    another hash and no ``repair``), or a tombstone. ``unproven``: the store could not show either; the write is retried
    and nothing that depends on it moves on."""

    written: set[str] = field(default_factory=set)
    inserted: set[str] = field(default_factory=set)
    superseded: set[str] = field(default_factory=set)
    unproven: set[str] = field(default_factory=set)

    @property
    def done(self) -> set[str]:
        return self.written | self.superseded


#: The longest one ``upsert_attributes_fenced`` call may take from its start until its last write lands. The store stops a
#: write that runs past it, and the call answers its documents unproven. The projector's catalog settle rests on this: a
#: page that checked the catalog before a change has landed or been dropped within this long.
PROJECTOR_PAGE_WRITE_DEADLINE_S = 60.0


@dataclass(frozen=True)
class WriterCapabilities:
    #: Some reader decides by this store's documents; the projector runs for a store only while one does.
    serves_readers: bool = False
    conditional_upsert: bool = True
    write_deadline_s: float = PROJECTOR_PAGE_WRITE_DEADLINE_S


@dataclass(frozen=True)
class StartupCheck:
    ok: bool
    #: Why the writer refused to start (no vector config allowed, replicas, server version); empty when ok.
    reason: str = ""


@dataclass(frozen=True)
class VersionRow:
    record_id: str
    fence: int
    doc_hash: str
    tombstone: bool
    connector_id: str = ""


class IndexWriterV2(ABC):
    """Fenced writes of document v2. The projector is the only caller.

    A write of the attribute part applies when the store holds no document (it is inserted, with ``insert_scope``'s
    scope part), when the stored fence is lower, or, with ``repair``, at an equal fence whose ``doc_hash`` differs.
    It replaces exactly ``ATTRIBUTE_PART_FIELDS`` and keeps every other stored field as stored.

    A write whose ``connector_id`` is not the stored document's, at the stored fence or a later one, is an insert: the
    record moved to that connector (a legacy KB rewritten onto the KB app), so the document is replaced whole with the new
    identity and the new connector's ``insert_scope``. The old connector's scope stamp says nothing about the new one,
    and a document left under the old id is one the new connector never holds (``holds_any``) and the old one's purge
    would remove. A hard-delete tombstone is still final.

    A call has ``write_deadline_s`` from its start: a write the store has not finished by then is not applied and its
    documents answer unproven."""

    #: ``WriterCapabilities.write_deadline_s``; a test lowers it on one writer.
    write_deadline_s: float = PROJECTOR_PAGE_WRITE_DEADLINE_S

    @abstractmethod
    def capabilities(self) -> WriterCapabilities:
        raise NotImplementedError

    @abstractmethod
    async def ensure_collection(self) -> StartupCheck:
        """Create the collection when missing. A store that cannot hold it answers ``ok=False`` and never raises for that."""
        raise NotImplementedError

    @abstractmethod
    async def upsert_attributes_fenced(self, docs: Sequence[IndexDocumentV2], *, insert_scope: InsertScope,
                                       repair: bool = False) -> FencedWriteOutcome:
        raise NotImplementedError

    @abstractmethod
    async def delete_fenced(self, org_id: str, connector_id: str, record_ids: Sequence[str], *,
                            deleted_at_ms: int) -> FencedWriteOutcome:
        """Each id ends as a tombstone at ``MAX_FENCE``, written even where no document was."""
        raise NotImplementedError

    @abstractmethod
    async def purge(self, org_id: str, connector_id: str | None) -> int:
        """Remove every document of the connector (None: of the org), tombstones included; how many were removed."""
        raise NotImplementedError

    @abstractmethod
    async def collect_tombstones(self, org_id: str, connector_id: str, *, deleted_before_ms: int, limit: int) -> int:
        """Remove at most ``limit`` hard-delete tombstones (fence ``MAX_FENCE``) older than ``deleted_before_ms``."""
        raise NotImplementedError

    @abstractmethod
    async def read(self, org_id: str, record_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """Whole stored documents by record id, tombstones included."""
        raise NotImplementedError

    @abstractmethod
    async def versions(self, org_id: str, connector_id: str | None, *, after: str | None, limit: int) -> list[VersionRow]:
        """The stored documents of the connector (None: of the org), tombstones included, by record id after ``after``."""
        raise NotImplementedError

    @abstractmethod
    async def holds_any(self, org_id: str, connector_id: str | None) -> bool:
        """Whether any document of the connector (None: of the org) is stored, tombstones included. A collection never
        created holds none."""
        raise NotImplementedError
