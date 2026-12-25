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


RECORD_TYPES: dict[str, RecordTypeSpec] = {t.name: t for t in (
    RecordTypeSpec(RecordType.TICKET.value, Family.WORK, TypedNode.TICKET),
    RecordTypeSpec(RecordType.CASE.value, Family.WORK, TypedNode.TICKET),
    # Releases and iterations are stored as projects are and carry the same fields.
    RecordTypeSpec(RecordType.PROJECT.value, Family.WORK, TypedNode.PROJECT),
    RecordTypeSpec(RecordType.RELEASE.value, Family.WORK, TypedNode.PROJECT),
    RecordTypeSpec(RecordType.ITERATION.value, Family.WORK, TypedNode.PROJECT),
    RecordTypeSpec(RecordType.PULL_REQUEST.value, Family.WORK, TypedNode.PULL_REQUEST),
    RecordTypeSpec(RecordType.DEAL.value, Family.WORK, TypedNode.DEAL),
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


def types_stored_as(*nodes: TypedNode) -> frozenset[str]:
    """The record types stored with one of ``nodes``."""
    return frozenset(t.name for t in RECORD_TYPES.values() if t.node in nodes)


TICKET_TYPES = types_stored_as(TypedNode.TICKET)
PROJECT_TYPES = types_stored_as(TypedNode.PROJECT)
DEAL_TYPES = types_stored_as(TypedNode.DEAL)
# A record with a ticket, project or pull request node has a state category.
WORK_ITEM_TYPES = types_stored_as(TypedNode.TICKET, TypedNode.PROJECT, TypedNode.PULL_REQUEST)
CONTENT_TYPES = types_in(Family.CONTENT)

__all__ = [
    "CONTENT_TYPES",
    "DEAL_TYPES",
    "PROJECT_TYPES",
    "RECORD_TYPES",
    "TICKET_TYPES",
    "WORK_ITEM_TYPES",
    "Family",
    "RecordTypeSpec",
    "TypedNode",
    "types_in",
    "types_stored_as",
]
