"""Conditions on stored node fields: of a conditional write (``update_node_fields_if``, ``update_nodes_if``,
``delete_nodes_if``) and of a page read (``get_documents_paginated(conditions=...)``).

``update_node_fields_if_match`` can say "this field equals that value" and,
with ``None``, "this field is absent". A write that must also pass while a field
is absent *or* not newer than a value ("``propsSrc`` is unset or at most the
stamp I hold") needs more words, and overloading ``None`` for them would make
every existing caller's meaning depend on the operator. So each condition names
its operator, and ``None`` is never a value here.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

EQ = "eq"
IS_NULL = "is_null"
NULL_OR_EQ = "null_or_eq"
NULL_OR_LE = "null_or_le"
ONE_OF = "one_of"
#: Passes unless the field holds boolean true: absent, null and any other value pass.
NOT_TRUE = "not_true"
#: Passes unless the field holds boolean false: absent, null and any other value pass.
NOT_FALSE = "not_false"
#: Passes only when the field holds boolean true.
IS_TRUE = "is_true"
#: Passes when the field is present and not null.
NOT_NULL = "not_null"
#: Passes only when the field holds a number at least the value.
GE = "ge"
#: Passes only when the field holds a string that contains the value, ignoring case: both are lowercased, İ is read as i
#: and a final sigma (ς) as σ, since stores lowercase these two letters differently.
CONTAINS_TEXT = "contains_text"

#: Operators that take no value.
NO_VALUE_OPS = frozenset({IS_NULL, NOT_TRUE, NOT_FALSE, IS_TRUE, NOT_NULL})
#: Operators that compare against a value.
VALUE_OPS = frozenset({EQ, NULL_OR_EQ, NULL_OR_LE, ONE_OF, GE, CONTAINS_TEXT})
OPS = VALUE_OPS | NO_VALUE_OPS


@dataclass(frozen=True)
class Cond:
    """One condition on a stored field: ``field`` ``op`` ``value``."""

    field: str
    op: str
    value: Any = None

    def __post_init__(self) -> None:
        if not self.field or not isinstance(self.field, str):
            raise ValueError("a condition names a field")
        if self.op not in OPS:
            raise ValueError(f"unknown condition operator {self.op!r}")
        if self.op in NO_VALUE_OPS:
            if self.value is not None:
                raise ValueError(f"{self.op} takes no value")
        elif self.value is None or isinstance(self.value, bool):
            # None would read as "absent" and a bool compares as an int: neither is a stamp or a counter.
            raise ValueError(f"{self.op} needs a value that is not None or a bool")
        if self.op in (NULL_OR_LE, GE) and not isinstance(self.value, (int, float)):
            raise ValueError(f"{self.op} compares numbers")
        if self.op == ONE_OF and (
            not isinstance(self.value, (list, tuple)) or not self.value or not all(isinstance(v, str) for v in self.value)
        ):
            raise ValueError("one_of takes a non-empty list of strings")
        if self.op == CONTAINS_TEXT and (not isinstance(self.value, str) or not self.value):
            raise ValueError("contains_text takes a non-empty string")


def fold_case(text: str) -> str:
    """How ``contains_text`` compares: lowercased, with İ read as i and a final sigma as σ (every provider spells the same)."""
    return text.replace("İ", "i").lower().replace("ς", "σ")


def check_conditions(conditions: Sequence[Cond]) -> None:
    """Raise ``ValueError`` for a write with no condition (use the unconditional update)."""
    if not conditions:
        raise ValueError("update_node_fields_if needs a condition")
    for cond in conditions:
        if not isinstance(cond, Cond):
            raise ValueError("conditions are Cond instances")


def holds(cond: Cond, document: Mapping[str, Any]) -> bool:
    """Whether ``document`` satisfies ``cond``. The reference every provider's statements implement."""
    current = document.get(cond.field)
    if cond.op == IS_NULL:
        return current is None
    if cond.op == NOT_NULL:
        return current is not None
    if cond.op == NOT_TRUE:
        return current is not True
    if cond.op == NOT_FALSE:
        return current is not False
    if cond.op == IS_TRUE:
        return current is True
    if cond.op == GE:
        return isinstance(current, (int, float)) and not isinstance(current, bool) and current >= cond.value
    if cond.op == EQ:
        return current is not None and current == cond.value
    if cond.op == NULL_OR_EQ:
        return current is None or current == cond.value
    if cond.op == ONE_OF:
        return current is not None and current in cond.value
    if cond.op == CONTAINS_TEXT:
        return isinstance(current, str) and fold_case(cond.value) in fold_case(current)
    # NULL_OR_LE: a non-number never passes (a stray string is not "older").
    if current is None:
        return True
    return isinstance(current, (int, float)) and not isinstance(current, bool) and current <= cond.value


#: The directions of an edge seen from the node it touches.
EDGE_DIRECTIONS = ("in", "out", "any")


@dataclass(frozen=True)
class EdgeSpec:
    """Which edges of a node count (``keys_with_edges``, ``delete_nodes_if``, ``edge_neighbors``).

    ``collection`` is one edge collection, or ``None`` for every edge collection of the graph; ``direction`` is seen
    from the node (``out``: the node is the edge's ``_from``); ``other_collection`` names the collection of the node at
    the other end, ``None`` for any; ``relationship_types`` keeps the edges whose ``relationshipType`` is one of them,
    empty for any (the type as the store records it: the edge's field, or on PostgreSQL its edge key where the field is
    not stored). An edge whose other end no longer exists still matches: a store without foreign keys can hold one.
    """

    collection: str | None = None
    direction: str = "any"
    other_collection: str | None = None
    relationship_types: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.direction not in EDGE_DIRECTIONS:
            raise ValueError(f"direction is one of {EDGE_DIRECTIONS}, not {self.direction!r}")
        if not isinstance(self.relationship_types, tuple) or not all(isinstance(t, str) and t for t in self.relationship_types):
            raise ValueError("relationship_types is a tuple of names")
        if self.relationship_types and not self.collection:
            raise ValueError("relationship_types needs an edge collection")

    def matches(self, collection: str, direction: str, other_collection: str, relationship_type: str | None) -> bool:
        """Whether one edge, seen from the node (``direction`` ``in`` or ``out``), is of this kind. The reference the
        providers' statements implement."""
        return (
            (self.collection is None or self.collection == collection)
            and self.direction in ("any", direction)
            and (self.other_collection is None or self.other_collection == other_collection)
            and (not self.relationship_types or relationship_type in self.relationship_types)
        )
