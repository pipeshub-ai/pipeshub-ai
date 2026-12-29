"""Rows in the PostgreSQL graph's stored form, and the order-free fold the verify compares.

A source row is mapped by the PostgreSQL provider's own helpers (``_edge``, ``_ekey``), so a copied row is the row the application would have
written. ``ident`` names a row in reports and in an accept-list file.
"""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import msgspec

from app.config.constants.arangodb import CollectionNames
from app.migrations.graph_to_pg.ports import Problem
from app.services.graph_db.postgres.base import _edge, _ekey

if TYPE_CHECKING:
    from collections.abc import Iterable

NODE, EDGE = "node", "edge"
_STORE_KEYS = ("_key", "_id", "_rev")
# The relationship types Neo4j keeps link references in; the other stores keep one collection, the type as each edge's ``kind``.
LINK_REF_TYPES = ("REFERS_TO", "LIVES_AT", "LIVED_AT")
# The PostgreSQL writer keeps a link in nodeRelations, keyed by its type (postgres/core.py batch_create_edges).
PG_EDGE_COLL = {"recordLinks": "nodeRelations", **dict.fromkeys(LINK_REF_TYPES, "linkRefs")}
_MOD = 1 << 256
# The access check reads these, and not only to admit: a record's group can also keep what is below a granted record out. So the copy is never exact without one.
ACCESS_ROWS = frozenset({(NODE, c) for c in ("groups", "recordGroups", "roles", "sourceAccounts", "teams")}
                        | {(EDGE, c) for c in ("authenticatedAs", "belongsTo", "inheritPermissions", "nodeRelations", "permission")})
_TIMES = frozenset({"createdAtTimestamp", "updatedAtTimestamp", "lastUpdatedTimestampAtSource"})
_APPS = CollectionNames.APPS.value
# Which person roles a connector's records carry, and how far that was worked out: derived from the person edges, which are copied. PostgreSQL's
# writers do not keep the set up to date, so a copied one that says it is complete would become wrong; without one it counts as not known.
_ROLE_CARRIERS = "roleCarrier"
# Neo4j turned an old knowledge base's record group into its app by changing the label, so these fields of a record group can still be on it;
# the other stores wrote a new app without them. One that can close or hide something is left out only while it does not: with any other value
# it stays, and PostgreSQL's schema refuses the app by the field's name.
_GROUP_FIELDS = frozenset({"attrRev", "changedAt", "lastSyncedCommit", "repoKey"})
_GROUP_FIELDS_OPEN: dict[str, Any] = {"accessRule": "OPEN", "accessOnly": False, "hideWeburl": False, "isDeletedAtSource": False, "isInternal": False}


def _left_out_of_app(field: str, value: object) -> bool:
    return field.startswith(_ROLE_CARRIERS) or field in _GROUP_FIELDS or (field in _GROUP_FIELDS_OPEN and value == _GROUP_FIELDS_OPEN[field])


def _encoded(parts: Any) -> bytes:
    try:
        return msgspec.json.encode(parts, order="sorted")
    except UnicodeEncodeError:      # an unpaired surrogate: escaped, so the refused row can still be named
        return json.dumps(parts, sort_keys=True).encode()


@dataclass(frozen=True, slots=True)
class Row:
    kind: str
    coll: str                      # the PostgreSQL collection
    key: tuple[str, ...]           # node: (id,); edge: (from_coll, from_id, to_coll, to_id, ekey)
    doc: dict[str, Any]            # as stored: no store keys, no top-level nulls

    @property
    def identity(self) -> tuple[str, ...]:
        """What PostgreSQL keeps one row of: a grant is one per pair, whatever its type (``batch_create_edges`` replaces the pair's grant
        of another type; only two written in one call both stand), so two source grants of a pair are one row that may lose one."""
        return self.key[:4] if self.coll == "permission" else self.key

    @property
    def ident(self) -> str:
        return _encoded([self.kind, self.coll, *self.identity]).decode()


def _stored(doc: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in doc.items() if v is not None and k not in _STORE_KEYS}


def node_row(coll: str, doc: dict[str, Any]) -> Row:
    """A node whose key is a string; the reader refuses any other before it gets here."""
    key = doc.get("_key", doc.get("id"))
    if not isinstance(key, str) or not key:
        raise ValueError(f"{coll}: a node without a string key")
    if coll == _APPS:
        doc = {k: v for k, v in doc.items() if not _left_out_of_app(k, v)}
    return Row(NODE, coll, (key,), {**_stored(doc), "id": key})


def edge_row(coll: str, edge: dict[str, Any]) -> Row:
    fc, fi, tc, ti, props = _edge(edge)
    pc = PG_EDGE_COLL.get(coll, coll)
    doc = _stored(props)
    return Row(EDGE, pc, (fc, fi, tc, ti, _ekey(pc, doc)), doc)


def canonical(v: Any) -> Any:
    """A value as PostgreSQL's jsonb holds it: a whole number is one number however it was written (``1`` and ``1.0``, ``-0.0`` and ``0``),
    and a whole float becomes the integer its decimal text names, as jsonb's numeric reads it (``1e20`` is 10**20, not the binary double)."""
    if isinstance(v, float) and v.is_integer():
        return int(Decimal(repr(v)))
    if isinstance(v, dict):
        return {k: canonical(x) for k, x in v.items()}
    if isinstance(v, list):
        return [canonical(x) for x in v]
    return v


def digest(row: Row) -> int:
    return int.from_bytes(hashlib.sha256(_encoded([row.kind, row.coll, row.key, canonical(row.doc)])).digest(), "big")


def access_digest(row: Row) -> int:
    """Equal for rows of one ident that give the same access: all but the times counts, so an unknown field is a difference. 0 for a row no
    access is read from."""
    if (row.kind, row.coll) not in ACCESS_ROWS:
        return 0
    return digest(replace(row, doc={k: v for k, v in row.doc.items() if k not in _TIMES}))


def entry(ident: str, diff: str, *digests: int) -> tuple[str, str, str]:
    """An accept-list entry: a row, the difference a person reviewed, and the digest(s) it had then. A later different difference is not
    accepted by it."""
    return ident, diff, ":".join(f"{d:064x}" for d in digests)


def bucket(row: Row) -> int:
    return hashlib.sha256(_encoded(row.identity)).digest()[0]


def collapsed(rows: Iterable[Row]) -> list[Problem]:
    """Source rows that become one PostgreSQL row, as preflight problems: a group of different rows loses all but one (the same row twice
    loses nothing). Each problem's keys are the entries verify will name for it: ``missing`` when the rows give different access, as the one
    PostgreSQL keeps then does not stand for the others."""
    groups: dict[str, list[Row]] = defaultdict(list)
    for r in rows:
        groups[r.ident].append(r)
    found = []
    for ident, g in groups.items():
        digests = {digest(r) for r in g}
        if len(digests) > 1:
            diff = "collapsed" if len({access_digest(r) for r in g}) == 1 else "missing"
            found.append(Problem("collapsed", f"{len(g)} source rows become one row of {g[0].coll}", tuple(sorted(entry(ident, diff, d) for d in digests))))
    return found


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
