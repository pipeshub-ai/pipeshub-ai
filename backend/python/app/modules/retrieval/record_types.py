"""The record types the record query reasons about, each with its family and the
typed node it is stored with. See ``docs/record-query.md``.

Every set of record types the field registry and the record query conditions
need (which records carry ticket fields, which a folder walk enters) is derived
from this one table, so adding a record type is one entry here and never an
edit to a hand-written list elsewhere.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from app.models.entities import RecordType


class Family(str, Enum):
    """What kind of thing a record is, across sources."""

    WORK = "work"  # tracked work: tickets, cases, projects, releases, iterations, pull requests, deals
    CONTENT = "content"  # files, folders, pages, lists: what a folder or page walk counts


class MembershipKind(str, Enum):
    """How a source records which records lie within a root record (``docs/record-query.md``, Hierarchy)."""

    PARENT_CHILD = "parent_child"  # PARENT_CHILD edges down from the root, within the root's family
    LINK = "link"  # one record-link hop from the root, in a declared direction
    PROPERTY = "property"  # a stored property of each member holds the root's id


class TypedNode(str, Enum):
    """The node a record IS_OF_TYPE, which holds its type-specific fields."""

    TICKET = "ticket"
    PROJECT = "project"
    PULL_REQUEST = "pull_request"
    DEAL = "deal"


@dataclass(frozen=True)
class RecordTypeSpec:
    name: str
    family: Family
    node: TypedNode | None = None
    # How a root of this type holds its sub-items when its connector has declared nothing: the mechanism the
    # connectors write for it. None: no default, so a root of this type needs a declaration.
    fallback_membership: MembershipKind | None = None


RECORD_TYPES: dict[str, RecordTypeSpec] = {t.name: t for t in (
    RecordTypeSpec(RecordType.TICKET.value, Family.WORK, TypedNode.TICKET, MembershipKind.PARENT_CHILD),
    RecordTypeSpec(RecordType.CASE.value, Family.WORK, TypedNode.TICKET, MembershipKind.PARENT_CHILD),
    # Releases and iterations are stored as projects are and carry the same fields.
    RecordTypeSpec(RecordType.PROJECT.value, Family.WORK, TypedNode.PROJECT),
    RecordTypeSpec(RecordType.RELEASE.value, Family.WORK, TypedNode.PROJECT),
    RecordTypeSpec(RecordType.ITERATION.value, Family.WORK, TypedNode.PROJECT),
    RecordTypeSpec(RecordType.PULL_REQUEST.value, Family.WORK, TypedNode.PULL_REQUEST),
    RecordTypeSpec(RecordType.DEAL.value, Family.WORK, TypedNode.DEAL, MembershipKind.PARENT_CHILD),
    RecordTypeSpec(RecordType.FILE.value, Family.CONTENT),
    RecordTypeSpec(RecordType.WEBPAGE.value, Family.CONTENT),
    RecordTypeSpec(RecordType.LINK.value, Family.CONTENT),
    RecordTypeSpec(RecordType.CODE_FILE.value, Family.CONTENT),
    RecordTypeSpec(RecordType.DATABASE.value, Family.CONTENT),
    RecordTypeSpec(RecordType.DATASOURCE.value, Family.CONTENT),
    RecordTypeSpec(RecordType.CONFLUENCE_PAGE.value, Family.CONTENT),
    RecordTypeSpec(RecordType.CONFLUENCE_BLOGPOST.value, Family.CONTENT),
    RecordTypeSpec(RecordType.SHAREPOINT_PAGE.value, Family.CONTENT),
    RecordTypeSpec(RecordType.SHAREPOINT_LIST.value, Family.CONTENT),
    RecordTypeSpec(RecordType.SHAREPOINT_LIST_ITEM.value, Family.CONTENT),
    RecordTypeSpec(RecordType.SHAREPOINT_DOCUMENT_LIBRARY.value, Family.CONTENT),
)}


def types_in(family: Family) -> frozenset[str]:
    """The record types of ``family``."""
    return frozenset(t.name for t in RECORD_TYPES.values() if t.family is family)


def family_of(record_type: object) -> Family | None:
    """The family of ``record_type``; None for a type the registry does not list."""
    spec = RECORD_TYPES.get(str(record_type))
    return spec.family if spec is not None else None


def fallback_membership(record_type: object) -> MembershipKind | None:
    """The membership a root of ``record_type`` has when its connector declared none."""
    spec = RECORD_TYPES.get(str(record_type))
    return spec.fallback_membership if spec is not None else None


def family_type_sets() -> list[list[str]]:
    """Each family's record types, sorted: what a store reads to keep a parent in its child's family."""
    return [sorted(types_in(f)) for f in Family]


def types_stored_as(*nodes: TypedNode) -> frozenset[str]:
    """The record types stored with one of ``nodes``."""
    return frozenset(t.name for t in RECORD_TYPES.values() if t.node in nodes)


TICKET_TYPES = types_stored_as(TypedNode.TICKET)
# A task is stored with a ticket too. It is not in the registry, which would let a walk over work items pass through it.
TICKET_BACKED_TYPES = TICKET_TYPES | {RecordType.TASK.value}
PROJECT_TYPES = types_stored_as(TypedNode.PROJECT)
DEAL_TYPES = types_stored_as(TypedNode.DEAL)
# A record with a ticket, project or pull request node has a state category.
WORK_ITEM_TYPES = types_stored_as(TypedNode.TICKET, TypedNode.PROJECT, TypedNode.PULL_REQUEST)
CONTENT_TYPES = types_in(Family.CONTENT)
WORK_TYPES = types_in(Family.WORK)

__all__ = [
    "CONTENT_TYPES",
    "DEAL_TYPES",
    "PROJECT_TYPES",
    "RECORD_TYPES",
    "TICKET_BACKED_TYPES",
    "TICKET_TYPES",
    "WORK_ITEM_TYPES",
    "WORK_TYPES",
    "Family",
    "MembershipKind",
    "RecordTypeSpec",
    "TypedNode",
    "fallback_membership",
    "family_of",
    "family_type_sets",
    "types_in",
    "types_stored_as",
]
