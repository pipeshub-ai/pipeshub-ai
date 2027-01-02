"""What a connector declares to have its source's own fields kept as record attributes.

An adapter states facts about its source and nothing else: each field's immutable id, label, value kind and who the
source shows it to, and how one source value is read. It never builds a key, picks an origin, a claim method or a
visibility class, and never names a shared (``*/``) attribute: the kit (``kit.py``) derives all of those, so every
adapter stores source-scoped keys only and fails closed the same way.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Protocol

from app.modules.attributes.claims import Unreadable
from app.modules.attributes.definition import AttributeType, Cardinality

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ["AttributeSource", "Declaration", "FieldSpec", "ProposedMapping", "Unreadable"]


@dataclass(frozen=True)
class FieldSpec:
    """One source field as the source describes it.

    ``audiences`` names the classes of person the source shows the field to, in the source's own terms (a help desk's
    agents and end users). None means the source does not say, which is read as hidden from everyone."""

    field_id: str
    label: str
    type: AttributeType
    audiences: frozenset[str] | None
    cardinality: Cardinality = Cardinality.ONE
    aliases: tuple[str, ...] = ()
    #: (option id, label) pairs of an ENUM field, in the source's order.
    enum_values: tuple[tuple[str, str], ...] = ()
    #: The source decides per record who sees the value.
    row_only: bool = False
    #: What the field is in a source with several kinds of field: the key's first part, so it can never change. A field
    #: id is unique across the source's kinds, unless the source sets ``field_ids_per_kind``.
    kind: str = ""
    #: The source still lists the field but has retired it (a deactivated field): kept, so its key and the values
    #: records hold still answer, and marked deprecated.
    deprecated: bool = False


@dataclass(frozen=True)
class ProposedMapping:
    """A source field the adapter expects to map onto a shared name once the shared vocabulary is signed. Carried for
    review only: nothing reads it to store, key or answer anything."""

    field_id: str
    shared_name: str
    strength: str = "close"


class Declaration(Protocol):
    """The connector declaration a source publishes for its roles, links and normalised fields."""

    version: int

    def validate(self) -> str: ...


class AttributeSource(ABC):
    """The per-connector part of an adapter. Every method is pure: the values come from the payload the sync's list
    call already returned, so reading them costs no request."""

    #: Prefix of the adapter's lifecycle log events (``<log_name>.claims.chunk_failed``).
    log_name: ClassVar[str]
    #: Every class of person who can open a record of this source. A field is open to the record's readers only when
    #: the source shows it to all of them.
    record_audiences: ClassVar[frozenset[str]]
    proposed_mappings: ClassVar[tuple[ProposedMapping, ...]] = ()
    #: Field ids are unique only within a kind (a Notion property id within its data source): the kit then names a
    #: field by ``kit.field_ref(kind, field_id)``, in ``field_order`` and in what ``record_fields`` returns, and refuses
    #: a field with no kind.
    field_ids_per_kind: ClassVar[bool] = False
    #: A field the definitions answer no longer lists stays in the catalog as deprecated and RESTRICTED
    #: (``AttributeKit.register``) instead of being dropped, so its key and the live keys' chunks survive and a field
    #: that returns is live under the same key. RESTRICTED keeps it out of what an asker may name, so a filter on it
    #: raises ``UnknownAttribute`` and its stored values are shown to nobody.
    deprecates_removed: ClassVar[bool] = False
    #: Field refs (as ``kit.spec_ref`` gives them) of fixed properties the source adds to every definitions pass and its
    #: list payload carries on every record whatever else is asked (Zendesk's and Linear's built-in properties). Each is
    #: in values chunk 1 and outside ``CHUNK_SIZE`` (``values_pass.assign_chunks``), so a source field placed before it
    #: can never push it into a later chunk. A user-defined field is never pinned: it is what the chunk bound is for.
    pinned_fields: ClassVar[frozenset[str]] = frozenset()

    @abstractmethod
    def field_spec(self, raw: Mapping[str, Any]) -> FieldSpec | None:
        """The field one item of the source's definitions answer describes; None when it is not an attribute (long
        text goes to text search, people to person roles, the source's own machinery nowhere)."""

    @abstractmethod
    def plain_value(self, raw: Any) -> Any:  # noqa: ANN401
        """One stored value, a scalar, from one source value (a list field's item, or the field's whole value); None
        only when the value holds nothing. Anything else this cannot read is an ``Unreadable``: the kit stores no key
        for a None, so an unread value given as None would read as empty.

        ``Unreadable`` (a group where people are listed, say) refuses the field's whole value on the record: the kit
        stores the unreadable marker, never the other items. A list item read as None, or any value that is not a
        scalar, is read the same way (``Unreadable.READ_FAILED``)."""

    def field_order(self, field_id: str) -> tuple[Any, ...]:
        """A stable order of the source's fields, so a field added later never pushes out one already kept."""
        return (field_id,)

    def record_fields(self, record: Mapping[str, Any]) -> Mapping[str, Any]:
        """Where a list-call item keeps its field values, by field id. A field whose value the payload holds only in
        part (a list the source cut, a computation it marks incomplete) maps to an ``Unreadable``, which the kit stores
        as the unreadable marker."""
        return record

    def unlisted_field(self, record: Mapping[str, Any], field_ref: str) -> Unreadable | None:
        """What a fetched field the record's payload does not list at all is: None when that means the record holds
        no value (the default), or an ``Unreadable`` when the source lists every field of the record's kind, empty or
        not, so a field missing from the payload was not read (an API version that leaves properties out, a field
        added after the record was read)."""
        return None

    def declaration(self) -> Declaration | None:
        """The source's connector declaration, when it publishes one."""
        return None
