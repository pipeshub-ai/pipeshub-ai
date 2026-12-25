"""Which records lie within a root record: the membership mechanism a connector
declares for a root record type, or the record-type registry's fallback when it
declared none. See ``docs/record-query.md`` (Hierarchy).

A connector declaration is graph data the connector writes and the engine reads
through a ``DeclarationReader``, for the asker's connectors only. Order of
authority per connector and root type:

1. a declared mechanism replaces the fallback (a connector that declares only a
   link gets no PARENT_CHILD walk);
2. undeclared, the registry's fallback runs: a non-zero result is exact, a zero
   is labelled, since the source may hold its sub-items another way;
3. no declaration and no fallback: a typed refusal, never a walk that answers 0.

A declaration names its mechanism as text: ``parent_child``, ``link:<relation>``
or ``property:<field>``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Protocol

from app.modules.retrieval.record_fields import field as field_spec
from app.modules.retrieval.record_types import MembershipKind, fallback_membership

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from app.modules.retrieval.entity_permissions import EntityAccessContext

# The version a connector node without a recorded completed sync version reads as: what connectors store today.
BASE_DECLARATION_VERSION = 1


class LinkDirection(str, Enum):
    OUT = "out"  # root -> member
    IN = "in"  # member -> root


@dataclass(frozen=True)
class Membership:
    kind: MembershipKind
    relation: str | None = None  # LINK: the record-link relation
    direction: LinkDirection = LinkDirection.OUT
    field: str | None = None  # PROPERTY: the registered field whose values hold the root's external id

    @classmethod
    def parse(cls, text: str, *, direction: LinkDirection | str = LinkDirection.OUT) -> Membership:
        """A declared mechanism; a ValueError for any other text, or a property naming no registered field."""
        kind, _, arg = str(text).strip().partition(":")
        if kind == MembershipKind.PARENT_CHILD.value and not arg:
            return cls(MembershipKind.PARENT_CHILD)
        if kind == MembershipKind.LINK.value and arg:
            return cls(MembershipKind.LINK, relation=arg, direction=LinkDirection(direction))
        if kind == MembershipKind.PROPERTY.value and arg:
            spec = field_spec(arg)
            if spec.property is None:
                raise ValueError(f"property membership needs a stored field, not {arg!r}")
            return cls(MembershipKind.PROPERTY, field=spec.name)
        raise ValueError(f"unknown membership mechanism {text!r}")


@dataclass(frozen=True)
class DeclaredMembership:
    membership: Membership
    # The declaration version that last changed this mechanism.
    version: int = BASE_DECLARATION_VERSION


@dataclass(frozen=True)
class ConnectorDeclaration:
    """What one connector instance declared, as the engine reads it: schema only, never a record value."""

    connector_id: str
    membership: Mapping[str, DeclaredMembership] = field(default_factory=dict)  # by root record type
    # The declaration version the connector's last completed full sync ran under.
    completed_version: int = BASE_DECLARATION_VERSION


class DeclarationReader(Protocol):
    """Reads the declarations of ``connector_ids`` (already narrowed to the asker's connectors). A connector that
    declared nothing is left out. A failed read raises: it is never read as "undeclared", which would change which
    mechanism answers."""

    async def __call__(
        self, context: EntityAccessContext, connector_ids: Sequence[str],
    ) -> Mapping[str, ConnectorDeclaration]: ...


async def no_declarations(context: EntityAccessContext, connector_ids: Sequence[str]) -> dict[str, ConnectorDeclaration]:
    """The reader until connectors write declarations: every connector is undeclared."""
    return {}


class Source(str, Enum):
    DECLARED = "declared"
    FALLBACK = "fallback"


@dataclass(frozen=True)
class Verdict:
    """The mechanism for one root, where it came from, and whether the connector has re-synced since it changed."""

    membership: Membership
    source: Source
    stale: bool = False


def membership_for(record_type: object, declaration: ConnectorDeclaration | None) -> Verdict | None:
    """The mechanism of a root of ``record_type`` from a connector with ``declaration``; None when neither the
    connector nor the registry says how such a root holds its sub-items."""
    declared = declaration.membership.get(str(record_type)) if declaration is not None else None
    if declared is not None:
        return Verdict(declared.membership, Source.DECLARED,
                       stale=declared.version > declaration.completed_version)
    kind = fallback_membership(record_type)
    return Verdict(Membership(kind), Source.FALLBACK) if kind is not None else None


__all__ = [
    "BASE_DECLARATION_VERSION",
    "ConnectorDeclaration",
    "DeclarationReader",
    "DeclaredMembership",
    "LinkDirection",
    "Membership",
    "Source",
    "Verdict",
    "membership_for",
    "no_declarations",
]
