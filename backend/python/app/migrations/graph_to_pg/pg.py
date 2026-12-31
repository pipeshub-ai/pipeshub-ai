"""The PostgreSQL side of the copy: ``PgGraphWriter`` writes a page through registered provider methods, ``PgGraphReader`` reads the copy back.

Every row is written and read in the install's org (row-level security). Nodes go through ``import_nodes`` (whole documents, every field the
source holds), edges through ``batch_create_edges`` (the application's edge writer, so a grant pair keeps one row as everywhere else).
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import msgspec

from app.core.org_context import for_org, org_of
from app.exceptions.graph_db_exceptions import TaxonomyNodeGoneError
from app.migrations.graph_to_pg.model import EDGE, NODE, Row
from app.schema.node_validator import SchemaValidationError
from app.services.graph_db.postgres.base import _VALIDATOR, _check_type_edge
from app.services.graph_db.postgres.graph_import import _NOT_JSONB, _bad_text

if TYPE_CHECKING:
    from app.core.db import KernelDB, Tx
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

JOB = "graph-to-pg"
_NO_TARGET = "{}: the node it links to is not in PostgreSQL: the source does not have it (delete the link there, clear the copy with reset --wipe-target, then copy again), or it was refused too"

_CENSUS_NODES = "/* pipeshub:graph_to_pg.census_nodes */ SELECT n.coll, count(*) AS n FROM graph.nodes n WHERE n.org_id = $1 GROUP BY n.coll"
_CENSUS_EDGES = "/* pipeshub:graph_to_pg.census_edges */ SELECT e.coll, count(*) AS n FROM graph.edges e WHERE e.org_id = $1 GROUP BY e.coll"
_PAGE_NODES = """/* pipeshub:graph_to_pg.page_nodes */ SELECT n.id, n.doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = $2 AND n.id > $3
    ORDER BY n.id LIMIT $4"""
# The primary key's own order, so each page is one range of it.
_PAGE_EDGES = """/* pipeshub:graph_to_pg.page_edges */ SELECT e.from_coll, e.from_id, e.to_coll, e.to_id, e.ekey, e.doc FROM graph.edges e
    WHERE e.org_id = $1 AND e.coll = $2 AND (e.from_id, e.from_coll, e.to_id, e.to_coll, e.ekey) > ($3, $4, $5, $6, $7)
    ORDER BY e.from_id, e.from_coll, e.to_id, e.to_coll, e.ekey LIMIT $8"""


def _not_storable(row: Row) -> str | None:
    try:
        json.dumps(row.doc, allow_nan=False, default=str)
        bad = _bad_text((row.key, row.doc))
    except ValueError:
        bad = True
    return f"{row.coll}: {_NOT_JSONB}" if bad else None


def refusal(row: Row) -> str | None:
    """Why ``import_nodes`` would refuse a node for what it holds; it names the field and the rule, never the value."""
    try:
        _VALIDATOR.validate_node(row.coll, row.doc)
    except SchemaValidationError as e:
        return str(e)
    return _not_storable(row)


class PgGraphWriter:
    def __init__(self, provider: PostgresGraphProvider, org: str) -> None:
        self._p, self._org = provider, org

    async def write(self, rows: list[Row]) -> list[tuple[str, str]]:
        """Writes one page (rows of one PostgreSQL collection and kind) and returns the refused rows as (ident, reason)."""
        if not rows:
            return []
        kind, coll = rows[0].kind, rows[0].coll
        assert all(r.kind == kind and r.coll == coll for r in rows), "a page holds one collection"
        with for_org(self._org, job=JOB):
            if kind == NODE:
                by_key = {r.key[0]: r for r in rows}
                return [(by_key[x.key].ident if x.key in by_key else f"{coll}: no key", x.reason)
                        for x in await self._p.import_nodes([r.doc for r in rows], coll)]
            refused, edges = [], []      # edges: (the row's ident, the edge)
            for r in rows:
                fc, fi, tc, ti, _ = r.key
                if (named := org_of(r.doc)) is not None and named != self._org:      # as import_nodes refuses a node naming another org
                    refused.append((r.ident, "the edge names another org"))
                    continue
                if why := _not_storable(r):      # PostgreSQL would refuse the whole page, naming no row
                    refused.append((r.ident, why))
                    continue
                try:      # the provider refuses the whole batch for one bad edge: check each first, and refuse that one alone
                    _check_type_edge(coll, fc)
                    _VALIDATOR.validate_edge(coll, r.doc)
                except (ValueError, SchemaValidationError) as e:
                    refused.append((r.ident, str(e)))
                    continue
                edges.append((r.ident, {**r.doc, "from_collection": fc, "from_id": fi, "to_collection": tc, "to_id": ti}))
            return refused + await self._write_edges(edges, coll)

    async def _write_edges(self, edges: list[tuple[str, dict[str, Any]]], coll: str) -> list[tuple[str, str]]:
        """The provider refuses a whole batch for a link to a category, topic or language that does not exist: those links are left out."""
        try:
            await self._p.batch_create_edges([e for _, e in edges], coll)
        except TaxonomyNodeGoneError as e:
            lost = {ident for ident, d in edges if (d["to_collection"], d["to_id"]) in e.nodes}
            if not lost:
                raise
            await self._p.batch_create_edges([d for ident, d in edges if ident not in lost], coll)
            return [(ident, _NO_TARGET.format(coll)) for ident, _ in edges if ident in lost]
        return []


class PgGraphReader:
    def __init__(self, db: KernelDB, org: str) -> None:
        self._db, self._org = db, org

    async def census(self) -> dict[tuple[str, str], int]:
        async def go(tx: Tx) -> dict[tuple[str, str], int]:
            return {**{(NODE, r["coll"]): r["n"] for r in await tx.fetch(_CENSUS_NODES, self._org)},
                    **{(EDGE, r["coll"]): r["n"] for r in await tx.fetch(_CENSUS_EDGES, self._org)}}
        with for_org(self._org, job=JOB):
            return await self._db.run(go)

    async def page(self, kind: str, coll: str, after: tuple[str, ...] | None, limit: int) -> tuple[list[Row], tuple[str, ...] | None]:
        """Rows after ``after`` (a row key) in key order, and the key to read on from (None at the end)."""
        async def go(tx: Tx) -> list[Any]:
            if kind == NODE:
                return list(await tx.fetch(_PAGE_NODES, self._org, coll, (after or ("",))[0], limit))
            fc, fi, tc, ti, k = after or ("", "", "", "", "")
            return list(await tx.fetch(_PAGE_EDGES, self._org, coll, fi, fc, ti, tc, k, limit))
        with for_org(self._org, job=JOB):
            got = await self._db.run(go)
        if kind == NODE:
            rows = [Row(NODE, coll, (r["id"],), msgspec.json.decode(r["doc"])) for r in got]
        else:
            rows = [Row(EDGE, coll, (r["from_coll"], r["from_id"], r["to_coll"], r["to_id"], r["ekey"]), msgspec.json.decode(r["doc"])) for r in got]
        return rows, (rows[-1].key if len(rows) == limit else None)
