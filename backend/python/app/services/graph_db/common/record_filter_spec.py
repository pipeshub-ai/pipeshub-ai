"""The record predicates the record-filter engine sends to a graph store (``app.modules.retrieval.record_filter``).

A spec is one clause of one filter kind. Every store reads it the same three ways: as a bounded count (the estimate),
as pages of candidate records in a keyset on record id, and as a condition on one record of a virtual record id (its
own fields and its own edges only, never another record's).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Union

if TYPE_CHECKING:
    from collections.abc import Mapping


@dataclass(frozen=True)
class PeopleSpec:
    """A record holds one of the edge types to one of the nodes: ``out_types`` run record -> person, ``in_types``
    person -> record. The nodes are the org's (the resolver drops other orgs' ids)."""

    user_ids: tuple[str, ...]
    person_ids: tuple[str, ...]
    out_types: tuple[str, ...]
    in_types: tuple[str, ...]

    @classmethod
    def from_ref(cls, ref: Mapping[str, Any]) -> PeopleSpec:
        """From a person ref as ``entity_permissions._person_ref`` builds it."""
        return cls(
            user_ids=tuple(sorted(set(ref.get("userIds") or ()))), person_ids=tuple(sorted(set(ref.get("personIds") or ()))),
            out_types=tuple(sorted(set(ref.get("outTypes") or ()))), in_types=tuple(sorted(set(ref.get("inTypes") or ()))),
        )

    def as_ref(self) -> dict[str, Any]:
        return {"userIds": list(self.user_ids), "personIds": list(self.person_ids),
                "outTypes": list(self.out_types), "inTypes": list(self.in_types)}


# One member today; a later kind (types, dates, tags) adds its spec here.
RecordFilterSpec = Union[PeopleSpec]

__all__ = ["PeopleSpec", "RecordFilterSpec"]
