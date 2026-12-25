"""The target of a graph copied from another graph store: whole node documents written as the source holds them.

Not part of ``IGraphDBProvider``: only the PostgreSQL provider is a copy target, and the application never calls it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class ImportRefusal:
    """A document the target did not write: its key (None when it had none) and why. The copy reports it; it is never dropped silently."""
    collection: str
    key: str | None
    reason: str


@runtime_checkable
class GraphImportTarget(Protocol):
    async def import_nodes(self, nodes: list[dict], collection: str, transaction: str | None = None) -> list[ImportRefusal]:
        """Write each node as its whole document, replacing a stored one of the same key, in the bound org. Every field is kept as given,
        including the ones an application upsert treats as insert-only or leaves alone on an existing node. Returns the refused nodes;
        the rest are written."""
        ...
