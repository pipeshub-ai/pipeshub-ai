"""Which values Neo4j stores as a property: a plain one, or a list of plain ones of one kind (texts, numbers, or True and
False) with no None in it. PostgreSQL and ArangoDB store any JSON, so a value they take can end a sync on Neo4j.

The unit tests' stand-ins for the store refuse what a real Neo4j refuses. ``test_sync_point_rekey_real_backends.py`` asks a
real one whether that is still so."""

from __future__ import annotations

from typing import Any


def _kind(value: object) -> str:
    if isinstance(value, bool):  # before numbers: True is an int to Python, and not to Neo4j
        return "truth values"
    return "numbers" if isinstance(value, (int, float)) else "texts" if isinstance(value, str) else type(value).__name__


def refused_by_neo4j(value: object) -> str | None:
    """What ``value`` is, when Neo4j does not store it as a property; None when it does."""
    if isinstance(value, (dict, set, frozenset)):
        return type(value).__name__
    if not isinstance(value, (list, tuple)):
        return None
    kinds = {_kind(item) for item in value}
    return None if len(kinds) <= 1 and kinds <= {"texts", "numbers", "truth values"} else f"a list of {' and '.join(sorted(kinds))}"


def storable(data: dict[str, Any]) -> dict[str, Any]:
    """A copy of what a sync point is to hold; raises, as Neo4j does, when one of the values cannot be stored."""
    for name, value in data.items():
        if (what := refused_by_neo4j(value)) is not None:
            raise TypeError(f"sync point property {name!r} holds {what}; Neo4j refuses it")
    return dict(data)
