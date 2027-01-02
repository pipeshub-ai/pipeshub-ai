"""ArangoDB as a copy source: every known collection, read in ``_key`` order.

The primary index is sorted by the key's bytes, so ``FILTER d._key > @after SORT d._key LIMIT @k`` reads one range of it per page, and a
page is one non-streaming query whose resources the server frees when the result is built. The cursor is the last ``_key`` read. AQL
compares strings by the server language instead (``"a" < "B"``); the pages are complete only while FILTER and SORT both run on the index,
which a test pins with keys whose two orders differ.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.edition import extra_node_collections
from app.migrations.graph_to_pg.model import (
    EDGE,
    LINK_REF_TYPES,
    NODE,
    PG_EDGE_COLL,
    collapsed,
    edge_row,
    node_row,
)
from app.migrations.graph_to_pg.ports import (
    Page,
    Problem,
    Stream,
    UnknownShape,
    refuse_rows_not_copied,
    source_removal_left,
)
from app.services.graph_db.arango.arango_http_provider import (
    EDGE_COLLECTIONS,
    NODE_COLLECTIONS,
    RECORD_VALUES_GONE_AT,
)
from app.services.graph_db.arango.connector_delete import DELETE_NOTES
from app.services.graph_db.attr_rev import RECORD_VALUES
from app.services.graph_db.deletion_log import DELETION_LOG
from app.services.graph_db.ingest_rows import INGEST_COLLECTIONS
from app.services.graph_db.memory_collections import MEMORY_NODE_COLLECTIONS

if TYPE_CHECKING:
    from app.services.graph_db.arango.arango_http_client import ArangoHTTPClient

# every node collection ensure_schema creates: memory's own are graph data too (PostgreSQL keeps them in graph.nodes)
_NODES = frozenset([*(n for n, _ in NODE_COLLECTIONS), *extra_node_collections(), *MEMORY_NODE_COLLECTIONS])
_EDGES = frozenset(n for n, _ in EDGE_COLLECTIONS)
_NOT_COPIED = frozenset({DELETION_LOG, RECORD_VALUES})      # created on every install; ``refuse_rows_not_copied`` says when rows stop the copy
# The provider's own collections, not graph data: never copied. Preflight refuses a copy while a custom source exists (stage.py).
NOT_GRAPH = frozenset(INGEST_COLLECTIONS)
_PAGE = "FOR d IN @@c FILTER d._key > @after SORT d._key LIMIT @k RETURN d"
_PAIRS = "FOR e IN @@c COLLECT f = e._from, t = e._to WITH COUNT INTO n FILTER n > 1 RETURN [f, t]"
_OF_PAIRS = "FOR p IN @pairs FOR e IN @@c FILTER e._from == p[0] AND e._to == p[1] RETURN e"
# A link kept in recordLinks and one left in nodeRelations become rows of one PostgreSQL collection: the edge index finds the shared pairs.
_CROSS = "FOR l IN @@a FOR e IN @@b FILTER e._from == l._from AND e._to == l._to RETURN [l, e]"
# the org a document names, as org_of reads it (orgId, else org_id): the PostgreSQL writer refuses a node or edge naming another org
_FOREIGN = "FOR d IN @@c LET o = d.orgId != null ? d.orgId : d.org_id FILTER o != null AND o != @org COLLECT WITH COUNT INTO n RETURN n"
# link references PostgreSQL has no key for (``_ekey``): the copy would stop at the first one it read
_UNKEYED_LINKS = ("FOR e IN @@c FILTER e.kind NOT IN @kinds OR (e.kind == 'REFERS_TO' AND (e.relation == null OR e.part == null)) "
                  "COLLECT kind = e.kind AGGREGATE n = COUNT(1), first = MIN(e._key) RETURN [kind, n, first]")
_PAIR_BATCH = 1000


class ArangoReader:
    name = "arangodb"

    def __init__(self, client: ArangoHTTPClient) -> None:
        self._c = client

    async def _aql(self, query: str, bind: dict[str, Any], batch: int = 1000) -> list[Any]:
        return await self._c.execute_aql(query, bind, batch_size=batch)

    async def streams(self) -> list[Stream]:
        names = await self._aql("FOR c IN COLLECTIONS() FILTER !STARTS_WITH(c.name, '_') RETURN c.name", {})
        # Not graph data: the custom sources' rows, and a connector delete's own, made by the first one and empty when none is running (``preflight``).
        names = [n for n in names if n not in NOT_GRAPH and n != DELETE_NOTES]
        unknown = sorted(n for n in names if n not in _NODES and n not in _EDGES and n not in _NOT_COPIED)
        if unknown:
            raise UnknownShape(f"collections with no mapping to the PostgreSQL graph: {unknown}")
        refuse_rows_not_copied({n: await self._rows_not_copied(n) for n in sorted(_NOT_COPIED.intersection(names))},
                               deletion_log=DELETION_LOG)
        return [Stream(NODE if n in _NODES else EDGE, n) for n in sorted(names) if n not in _NOT_COPIED]

    async def _rows_not_copied(self, coll: str) -> int:
        """The rows of ``coll`` that hold something the copy would lose. A delete leaves a ``recordValues`` tombstone (no values,
        only ``goneAt``) that the TTL index removes minutes later: counting it would refuse every copy soon after any delete."""
        if coll == RECORD_VALUES:
            return (await self._aql("RETURN COUNT(FOR v IN @@c FILTER v.@gone == null RETURN 1)",
                                    {"@c": coll, "gone": RECORD_VALUES_GONE_AT}))[0]
        return (await self._aql("RETURN LENGTH(@@c)", {"@c": coll}))[0]

    async def page(self, stream: Stream, after: str | None, limit: int) -> Page:
        docs = await self._aql(_PAGE, {"@c": stream.coll, "after": after or "", "k": limit}, batch=limit)
        rows = [node_row(stream.coll, d) if stream.kind == NODE else edge_row(stream.coll, d) for d in docs]
        return Page(rows, docs[-1]["_key"] if len(docs) == limit else None)

    async def organizations(self) -> list[str]:
        if "organizations" not in {s.coll for s in await self.streams()}:
            return []
        return await self._aql("FOR o IN organizations FILTER o.isExternal != true RETURN o._key", {})

    async def count(self, stream: Stream) -> int:
        return (await self._aql("RETURN LENGTH(@@c)", {"@c": stream.coll}))[0]      # the collection's stored count

    async def read_only(self) -> bool:
        return await self._c.server_mode() == "readonly"

    async def uptime(self) -> float:
        return await self._c.server_uptime()

    async def preflight(self, org: str) -> list[Problem]:
        streams = await self.streams()
        foreign = {s.name: (await self._aql(_FOREIGN, {"@c": s.coll, "org": org}))[0] for s in streams}
        problems = [Problem("foreign_org", f"{name}: {n} rows name another org") for name, n in foreign.items() if n]
        if await self._c.collection_exists(DELETE_NOTES, raise_on_error=True) and await self.count(Stream(NODE, DELETE_NOTES)):
            # The notes hold the ids the delete stashed before deleting; a retry on PostgreSQL would not find the ones already gone.
            problems.append(Problem("connector_delete_running", "connector deletes are running or failed partway: finish or retry them, then copy"))
        problems += source_removal_left(sum([await self.count(Stream(NODE, c)) for c in INGEST_COLLECTIONS
                                             if await self._c.collection_exists(c, raise_on_error=True)]))
        edges = {s.coll for s in streams if s.kind == EDGE}
        links = CollectionNames.LINK_REFS.value
        if links in edges and (unkeyed := await self._aql(_UNKEYED_LINKS, {"@c": links, "kinds": LINK_REF_TYPES})):
            problems += [Problem("link_reference", f"{links}: {n} edges of kind {kind!r} are of no kind this version knows, or name no relation or part; "
                                 f"the first by key is {first}") for kind, n, first in unkeyed]
            edges.remove(links)      # they have no PostgreSQL key to compare below
        candidates = []          # edges sharing a pair with another: the rows that may become one PostgreSQL row
        for coll in sorted(edges):
            pairs = await self._aql(_PAIRS, {"@c": coll})
            for i in range(0, len(pairs), _PAIR_BATCH):
                candidates += [edge_row(coll, e) for e in await self._aql(_OF_PAIRS, {"@c": coll, "pairs": pairs[i:i + _PAIR_BATCH]})]
        for a, b in ((x, y) for x, y in PG_EDGE_COLL.items() if x in edges and y in edges):
            for la, eb in await self._aql(_CROSS, {"@a": a, "@b": b}):
                candidates += [edge_row(a, la), edge_row(b, eb)]      # a row found twice adds nothing: groups differ by their digests
        return problems + collapsed(candidates)
