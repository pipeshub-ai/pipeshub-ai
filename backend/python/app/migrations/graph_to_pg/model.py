"""Rows in the PostgreSQL graph's stored form, and the order-free fold the verify compares.

A source row is mapped by the PostgreSQL provider's own helpers (``_edge``, ``_ekey``), so a copied row is the row the application would have
written. ``ident`` names a row in reports and in an accept-list file.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

import msgspec

from app.services.graph_db.postgres.base import _edge, _ekey

NODE, EDGE = "node", "edge"
_STORE_KEYS = ("_key", "_id", "_rev")
# The PostgreSQL writer keeps a link in nodeRelations, keyed by its type (postgres/core.py batch_create_edges).
PG_EDGE_COLL = {"recordLinks": "nodeRelations"}
_MOD = 1 << 256


@dataclass(frozen=True, slots=True)
class Row:
    kind: str
    coll: str                      # the PostgreSQL collection
    key: tuple[str, ...]           # node: (id,); edge: (from_coll, from_id, to_coll, to_id, ekey)
    doc: dict[str, Any]            # as stored: no store keys, no top-level nulls

    @property
    def ident(self) -> str:
        return msgspec.json.encode([self.kind, self.coll, *self.key]).decode()


def _stored(doc: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in doc.items() if v is not None and k not in _STORE_KEYS}


def node_row(coll: str, doc: dict[str, Any]) -> Row:
    """A node whose key is a string; the reader refuses any other before it gets here."""
    key = doc.get("_key", doc.get("id"))
    if not isinstance(key, str) or not key:
        raise ValueError(f"{coll}: a node without a string key")
    return Row(NODE, coll, (key,), {**_stored(doc), "id": key})


def edge_row(coll: str, edge: dict[str, Any]) -> Row:
    fc, fi, tc, ti, props = _edge(edge)
    pc = PG_EDGE_COLL.get(coll, coll)
    doc = _stored(props)
    return Row(EDGE, pc, (fc, fi, tc, ti, _ekey(pc, doc)), doc)


def digest(row: Row) -> int:
    return int.from_bytes(hashlib.sha256(msgspec.json.encode([row.kind, row.coll, row.key, row.doc], order="sorted")).digest(), "big")


def bucket(row: Row) -> int:
    return hashlib.sha256(msgspec.json.encode(row.key)).digest()[0]


class Fold:
    """A count and a sum of digests: equal for the same rows in any order, unequal (but for a 2^-256 chance) for any other."""
    __slots__ = ("n", "s")

    def __init__(self) -> None:
        self.n, self.s = 0, 0

    def add(self, d: int) -> None:
        self.n += 1
        self.s = (self.s + d) % _MOD

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Fold) and (self.n, self.s) == (other.n, other.s)

    __hash__ = None  # type: ignore[assignment]
