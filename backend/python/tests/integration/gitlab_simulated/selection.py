"""Which ``gitlab`` job of backend-matrix.yml runs a simulator test. Kept free of imports so a unit test can check it cheaply."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable


def graph_free(fixturenames: Iterable[str]) -> bool:
    """A test without a ``world`` uses no graph store, so its id carries no store name for ``-k neo4j`` or ``-k arango`` to match: it is
    marked ``graph_free``, and the Neo4j job selects that marker."""
    return "world" not in set(fixturenames)
