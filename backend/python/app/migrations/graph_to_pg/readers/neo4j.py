"""Neo4j as a copy source: nodes by label in id order, relationships by type from their start node, so each is read once.

A node page is one range of the label's ``id`` uniqueness constraint, whose range index holds the ids in order, so the read needs no sort.
Sync points have no id there: they are sorted by their key, page by page, and an install holds a few per connector.
A relationship stream walks the start labels that hold its type (the count store says which) and, per label, the start nodes in ``id``
order, ending a page only after a whole start node. A start node with more relationships of the type than a page holds is read alone, its
read transaction kept open across pages; a run stopped inside it, or a page asked for again, reads that node again from its first
relationship. The cursor is always the source's own ``id``, never ``elementId``, which the server may reuse. Every read is a read
transaction with a timeout. One server: on a cluster each read may reach another member, and the uptime another server's.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from itertools import combinations
from typing import TYPE_CHECKING, Any

import msgspec
from neo4j import READ_ACCESS, Query
from neo4j.exceptions import Neo4jError

from app.config.constants.arangodb import CollectionNames
from app.config.constants.neo4j import (
    COLLECTION_TO_LABEL,
    EDGE_COLLECTION_TO_RELATIONSHIP,
    collection_to_label,
    edge_collection_to_relationship,
)
from app.edition import extra_node_collections
from app.migrations.graph_to_pg.model import (
    EDGE,
    LINK_REF_TYPES,
    NODE,
    PG_EDGE_COLL,
    Row,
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
)
from app.services.graph_db.deletion_log import (
    DELETION_LOG_NEO4J_LABEL as DELETION_LOG_LABEL,
)
from app.services.graph_db.ingest_rows import INGEST_COLLECTIONS
from app.services.graph_db.memory_collections import MEMORY_NODE_COLLECTIONS
from app.services.graph_db.neo4j.ingest_rows import INGEST_LABELS
from app.services.graph_db.neo4j.neo4j_client import TRANSACTION_TIMED_OUT
from app.services.graph_db.neo4j.neo4j_provider import (
    SCHEMA_MIGRATION_LABEL,
    TAXONOMY_ALIAS_LABEL,
    TAXONOMY_ALIAS_REL,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

# A hub node's relationships are one read transaction, held while PostgreSQL writes its pages; this bounds it (and every other read).
TX_TIMEOUT_ENV = "GRAPH_TO_PG_NEO4J_TX_TIMEOUT"
TX_TIMEOUT = 3600.0
_DELETE_HANDLE = "ConnectorDeleteHandle"
# Labels the provider sets beside a node's collection label, derived from the node's own state: PostgreSQL derives its own.
DERIVED_LABELS = frozenset({"RecordWaiting", "KhDeleted", "KhFolder", "KhHidesChildren", "KhInherits", "KhMultiParent", "KhPlaceholder"})
# Nodes and relationships the provider keeps for itself, not graph data: never copied. Another build adds its own here.
NOT_GRAPH: dict[str, str] = {
    SCHEMA_MIGRATION_LABEL: "the provider's record of its own data migrations",
    TAXONOMY_ALIAS_LABEL: "an index of taxonomy aliases, which the copied taxonomy nodes hold themselves",
    TAXONOMY_ALIAS_REL: "links a TaxonomyAlias to its node",
    _DELETE_HANDLE: "ids a running connector delete must report (preflight refuses a copy while one exists)",
    "KhScope": "the browse's derived access scopes",
    "KhScopeMeta": "the stamp of the browse's derived access scopes",
    # preflight refuses a copy while a custom source exists (stage.py), so what these hold then belongs to a removed one
    **dict.fromkeys(INGEST_LABELS, "a custom source's own rows"),
}

_UNIQUE_IDS = ("SHOW CONSTRAINTS YIELD labelsOrTypes, properties, type, entityType WHERE entityType = 'NODE' AND properties = ['id'] "
               "AND type CONTAINS 'UNIQUENESS' RETURN labelsOrTypes[0] AS label")
# The provider writes a sync point under its syncPointKey and no id: it takes the id PostgreSQL's own writer gives a new point, its key.
_NODE_ID = {"syncPoints": "coalesce(n.id, n.syncPointKey)"}
_BAD_ID = "{i} IS NULL OR NOT {i} IS :: STRING NOT NULL OR {i} = ''"
# The paging misses a node whose id is missing or not a string (indexes hold no nulls, and a string range holds no numbers).
_NODE_CHECK = (f"MATCH (n:`{{l}}`) RETURN count(CASE WHEN {_BAD_ID} THEN 1 END) AS bad_id, "
               "count(CASE WHEN coalesce(n.orgId, n.org_id) <> $org THEN 1 END) AS foreign")
_NODES = "MATCH (n:`{l}`) WHERE {i} > $after WITH n ORDER BY {i} LIMIT $k RETURN {i} AS id, properties(n) AS doc, labels(n) AS labels"
# Two points under one id or one key would lose one; relationships name a node by the id it stores.
_POINT_CHECK = ("MATCH (n:`{l}`) WITH {i} AS i, n.syncPointKey AS k, n.id IS NULL AND EXISTS {{ (n)--() }} AS tied "
                "RETURN count(i) - count(DISTINCT i) AS ids, count(k) - count(DISTINCT k) AS keys, count(CASE WHEN tied THEN 1 END) AS tied")
_EDGES = """MATCH (n:`{l}`) WHERE n.id > $after AND EXISTS {{ (n)-[:`{t}`]->() }} WITH n ORDER BY n.id LIMIT $k
    MATCH (n)-[r:`{t}`]->(m) RETURN n.id AS f, labels(n) AS fl, m.id AS t, labels(m) AS tl, properties(r) AS p ORDER BY n.id"""
_EDGE_COLS = "type(r) AS rt, a.id AS f, labels(a) AS fl, b.id AS t, labels(b) AS tl, properties(r) AS p"
# Parallel relationships, with no aggregation: Expand(Into) counts a pair's relationships from whichever end has fewer, so a hub (the
# organization of org-wide grants) costs its degree in time and nothing in memory.
_PAIRS = "MATCH (a:`{l}`)-[r:`{t}`]->(b) WHERE COUNT {{ (a)-[:`{t}`]->(b) }} > 1 RETURN " + _EDGE_COLS
# Relationships of two types that become rows of one PostgreSQL collection: the pairs that hold both, again per start node.
_CROSS = ("MATCH (a:`{l}`) WHERE EXISTS {{ (a)-[:`{ta}`]->() }} AND EXISTS {{ (a)-[:`{tb}`]->() }} CALL (a) {{ MATCH (a)-[r:`{ta}`|`{tb}`]->(b) "
          "WITH b, collect(r) AS rs WHERE any(x IN rs WHERE type(x) = $ta) AND any(x IN rs WHERE type(x) = $tb) UNWIND rs AS r RETURN b, r }} "
          "RETURN " + _EDGE_COLS)
# link references PostgreSQL has no key for (``_ekey``): the copy would stop at the first one it read
_UNKEYED_LINKS = "MATCH ()-[r:REFERS_TO]->() WHERE r.relation IS NULL OR r.part IS NULL RETURN count(r)"
_EDGE_FOREIGN = "MATCH ()-[r:`{t}`]->() RETURN count(CASE WHEN coalesce(r.orgId, r.org_id) <> $org THEN 1 END)"


def label_map() -> dict[str, str]:
    """Neo4j label -> collection, for every collection the application keeps (the provider's own ``collection_to_label``)."""
    colls = dict.fromkeys([*COLLECTION_TO_LABEL, *(n for n, _ in NODE_COLLECTIONS), *extra_node_collections(), *MEMORY_NODE_COLLECTIONS])
    return _one_to_one({collection_to_label(c): c for c in colls}, colls)


def type_map() -> dict[str, str]:
    """Neo4j relationship type -> edge collection (``RECORD_LINK`` -> ``recordLinks``, which PostgreSQL keeps in ``nodeRelations``).
    ``linkRefs`` has no type of its own here: each of ``LINK_REF_TYPES`` is a stream by its own name (``PG_EDGE_COLL``)."""
    edges = (n for n, _ in EDGE_COLLECTIONS if n != CollectionNames.LINK_REFS.value)
    colls = dict.fromkeys([*EDGE_COLLECTION_TO_RELATIONSHIP, *edges, *LINK_REF_TYPES])
    return _one_to_one({edge_collection_to_relationship(c): c for c in colls}, colls)


def _one_to_one(names: dict[str, str], colls: dict[str, None]) -> dict[str, str]:
    if len(names) != len(colls):
        raise UnknownShape("two collections share a Neo4j label or relationship type")
    return names


def _cursor(label: str, after: str, sent: int = 0) -> str:
    """After start node ``after`` of ``label``; with ``sent``, inside the next start node, that many of its relationships already paged."""
    return msgspec.json.encode([label, after, sent]).decode()


@dataclass
class _Hub:
    """The open read of a relationship page: the start node being read (``cur``), the last one read whole (``last``)."""
    label: str
    k: int
    records: AsyncIterator[dict[str, Any]]
    close: Callable[[], Awaitable[None]]
    last: str
    cur: str | None = None
    nodes: int = 0
    sent: int = 0
    cursor: str | None = None


class Neo4jReader:
    name = "neo4j"

    def __init__(self, provider: Neo4jProvider, *, timeout: float | None = None) -> None:
        self._p, self._timeout = provider, timeout or float(os.environ.get(TX_TIMEOUT_ENV, TX_TIMEOUT))
        self._labels, self._types = label_map(), type_map()
        self._starts: dict[str, list[tuple[str, int]]] | None = None
        self._hubs: dict[str, _Hub] = {}

    def _session(self) -> Any:
        client = self._p.client
        if client is None or client.driver is None:
            raise RuntimeError("the Neo4j provider is not connected")
        return client.driver.session(database=client.database, default_access_mode=READ_ACCESS)

    async def _read(self, query: str, **params: Any) -> list[dict[str, Any]]:
        async with self._session() as s:
            return await (await s.run(Query(query, timeout=self._timeout), params)).data()

    async def _one(self, query: str, **params: Any) -> Any:
        return next(iter((await self._read(query, **params))[0].values()))

    def _coll(self, labels: list[str]) -> str:
        known = [self._labels[x] for x in labels if x in self._labels]
        if len(known) != 1:
            raise UnknownShape(f"a node labelled {sorted(labels)} is in {len(known)} collections; it must be in exactly one")
        return known[0]

    async def streams(self) -> list[Stream]:
        labels = [r["label"] for r in await self._read("CALL db.labels() YIELD label RETURN label")]
        types = [r["t"] for r in await self._read("CALL db.relationshipTypes() YIELD relationshipType AS t RETURN t")]
        unmapped = [x for x in labels if x not in self._labels and x not in DERIVED_LABELS and x != DELETION_LOG_LABEL and x not in NOT_GRAPH]
        # db.labels() also names a label that only an index or a constraint uses: with no node there is nothing to copy.
        # These names come from the store, not from the fixed mapping, so they go in as a parameter: one scan, only when there are any.
        held = [r["label"] for r in await self._read(
            "MATCH (n) UNWIND labels(n) AS label WITH label WHERE label IN $labels RETURN DISTINCT label", labels=unmapped)] if unmapped else []
        unknown = sorted({*held, *(t for t in types if t not in self._types and t not in NOT_GRAPH)})
        if unknown:
            raise UnknownShape(f"labels or relationship types with no mapping to the PostgreSQL graph: {unknown}")
        if DELETION_LOG_LABEL in labels:
            refuse_rows_not_copied({DELETION_LOG_LABEL: await self._one("MATCH (n:`DeletionLog`) RETURN count(n)")})
        return sorted([Stream(NODE, self._labels[x]) for x in labels if x in self._labels]
                      + [Stream(EDGE, self._types[t]) for t in types if t in self._types], key=lambda s: (s.kind, s.coll))

    async def starts(self) -> dict[str, list[tuple[str, int]]]:
        """Per relationship type, the start labels that hold it and how many, from the count store (no scan)."""
        if self._starts is None:
            streams = await self.streams()
            labels = [collection_to_label(s.coll) for s in streams if s.kind == NODE and await self.count(s)]
            out: dict[str, list[tuple[str, int]]] = {}
            for t in (edge_collection_to_relationship(s.coll) for s in streams if s.kind == EDGE):
                counts = [(x, await self._one(f"MATCH (:`{x}`)-[r:`{t}`]->() RETURN count(r)")) for x in labels]
                out[t] = [(x, n) for x, n in counts if n]
            self._starts = out
        return self._starts

    async def count(self, stream: Stream) -> int:
        """From the count store: every node of the label, every relationship of the type, which paging must all read."""
        if stream.kind == NODE:
            return await self._one(f"MATCH (n:`{collection_to_label(stream.coll)}`) RETURN count(n)")
        return await self._one(f"MATCH ()-[r:`{edge_collection_to_relationship(stream.coll)}`]->() RETURN count(r)")

    async def organizations(self) -> list[str]:
        return [r["id"] for r in await self._read(f"MATCH (o:`{collection_to_label('organizations')}`) WHERE NOT coalesce(o.isExternal, false) RETURN o.id AS id ORDER BY id")]

    async def uptime(self) -> float:
        """The JVM's uptime (the java.lang Runtime bean), which a restart of the server resets; Community Edition has no other.

        Only a restart is found. The operator keeps the source read-only from bulk through verify: on Community Edition only a restart
        lifts read-only, but a server that changes access at run time could take a write and turn read-only again unseen."""
        ms = await self._one("CALL dbms.queryJmx('java.lang:type=Runtime') YIELD attributes RETURN attributes.Uptime.value")
        if not isinstance(ms, int):
            raise RuntimeError("the Neo4j server did not give its uptime")
        return ms / 1000

    async def read_only(self) -> bool:
        rows = await self._read("SHOW DATABASES YIELD name, access WHERE name = $db RETURN access", db=self._p.client.database.lower())
        return bool(rows) and all(r["access"] == "read-only" for r in rows)

    def node(self, coll: str, doc: dict[str, Any]) -> Row:
        return node_row(coll, self._p._neo4j_to_arango_node(doc, coll, in_place=True))

    def edge(self, coll: str, rec: dict[str, Any], from_coll: str | None = None) -> Row:
        e = self._p._neo4j_to_arango_edge(rec["p"], coll)
        if coll in LINK_REF_TYPES:
            e["kind"] = coll
        return edge_row(coll, {**e, "_from": f"{from_coll or self._coll(rec['fl'])}/{rec['f']}", "_to": f"{self._coll(rec['tl'])}/{rec['t']}"})

    async def page(self, stream: Stream, after: str | None, limit: int) -> Page:
        if stream.kind == NODE:
            label = collection_to_label(stream.coll)
            got = await self._read(_NODES.format(l=label, i=_NODE_ID.get(stream.coll, "n.id")), after=after or "", k=limit)
            for r in got:
                if self._coll(r["labels"]) != stream.coll:
                    raise UnknownShape(f"a {label} node is also in {self._coll(r['labels'])}")
            return Page([self.node(stream.coll, {**r["doc"], "id": r["id"]}) for r in got], got[-1]["id"] if len(got) == limit else None)
        return await self._edge_page(stream, after, limit)

    async def _open(self, label: str, rel: str, after: str, k: int) -> tuple[AsyncIterator[dict[str, Any]], Callable[[], Awaitable[None]]]:
        session = self._session()
        try:
            tx = await session.begin_transaction(timeout=self._timeout)
        except BaseException:
            await session.close()
            raise

        async def close() -> None:
            try:
                await tx.close()
            finally:
                await session.close()
        try:
            result = await tx.run(_EDGES.format(l=label, t=rel), {"after": after, "k": k})
        except BaseException:
            await close()
            raise
        return (r.data() async for r in result), close

    async def _edge_page(self, stream: Stream, after: str | None, limit: int) -> Page:
        rel = edge_collection_to_relationship(stream.coll)
        labels = [x for x, _ in (await self.starts()).get(rel, [])]
        hub = self._hubs.pop(stream.name, None)
        if hub is None or hub.cursor != after:      # a page asked for again (or after a stop) reads its start node from the first relationship
            if hub is not None:
                await hub.close()
            if not after:
                if not labels:
                    return Page([], None)
                label, last = labels[0], ""
            else:
                label, last, _ = msgspec.json.decode(after)
                if label not in labels:
                    raise UnknownShape(f"{stream.name}: the saved cursor is in {label}, which holds none of {rel} now")
            hub = _Hub(label, limit, *await self._open(label, rel, last, limit), last=last)
        try:
            return await self._fill(stream, hub, labels, limit)
        except Neo4jError as e:
            await hub.close()
            if TRANSACTION_TIMED_OUT in (e.code or ""):
                raise RuntimeError(f"{stream.name}: reading {hub.label} {hub.cur} ran past {self._timeout:g} s; raise {TX_TIMEOUT_ENV}") from e
            raise
        except BaseException:
            await hub.close()
            raise

    async def _fill(self, stream: Stream, hub: _Hub, labels: list[str], limit: int) -> Page:
        rows, part, from_coll = [], [], self._labels[hub.label]
        while True:
            rec = await anext(hub.records, None)
            if rec is None:                                    # the read is done: the label too, unless it stopped at k start nodes
                rows += part
                hub.last = hub.cur if hub.cur is not None else hub.last
                await hub.close()
                if hub.nodes == hub.k:
                    return Page(rows, _cursor(hub.label, hub.last))
                nxt = labels.index(hub.label) + 1 if hub.label in labels else len(labels)
                return Page(rows, _cursor(labels[nxt], "") if nxt < len(labels) else None)
            if rec["f"] != hub.cur:
                if hub.cur is not None:
                    rows, part, hub.last = rows + part, [], hub.cur
                if len(rows) >= limit:
                    await hub.close()
                    return Page(rows, _cursor(hub.label, hub.last))
                hub.cur, hub.nodes, hub.sent = rec["f"], hub.nodes + 1, 0
            part.append(self.edge(stream.coll, rec, from_coll))
            if len(part) >= limit:
                if rows:                                       # end before this node; the next page reads it alone
                    await hub.close()
                    return Page(rows, _cursor(hub.label, hub.last))
                hub.sent += len(part)
                hub.cursor = _cursor(hub.label, hub.last, hub.sent)   # a hub node: go on from here, or (any other way) read it again
                self._hubs[stream.name] = hub
                return Page(part, hub.cursor)

    async def preflight(self, org: str) -> list[Problem]:
        streams = await self.streams()
        nodes = [s.coll for s in streams if s.kind == NODE]
        unique = {r["label"] for r in await self._read(_UNIQUE_IDS)}
        problems = [Problem("no_unique_id", f"{collection_to_label(c)}: no uniqueness constraint on id, so its nodes cannot be read in id order")
                    for c in nodes if collection_to_label(c) not in unique and await self.count(Stream(NODE, c))]      # an empty label has none to read
        if handles := await self._one(f"MATCH (h:`{_DELETE_HANDLE}`) RETURN count(h)"):
            # The handles hold the ids the delete stashed before deleting; a retry on PostgreSQL would not find the ones already gone.
            problems.append(Problem("connector_delete_running", f"{handles} connector deletes are running or failed partway: "
                                    "finish or retry them, then copy"))
        problems += source_removal_left(sum([await self.count(Stream(NODE, c)) for c in INGEST_COLLECTIONS]))
        for c in nodes:
            got = (await self._read(_NODE_CHECK.format(l=collection_to_label(c), i=_NODE_ID.get(c, "n.id")), org=org))[0]
            if got["bad_id"]:
                problems.append(Problem("node_id", f"{c}: {got['bad_id']} nodes have no string id"))
            if got["foreign"]:
                problems.append(Problem("foreign_org", f"{c}: {got['foreign']} nodes name another org"))
        if "syncPoints" in nodes:
            got = (await self._read(_POINT_CHECK.format(l=collection_to_label("syncPoints"), i=_NODE_ID["syncPoints"])))[0]
            if any(got.values()):
                problems.append(Problem("sync_point", f"syncPoints: {got['ids']} share an id with another, {got['keys']} share a syncPointKey, "
                                        f"{got['tied']} have relationships and no id"))
        held = sum([await self.count(Stream(NODE, c)) for c in nodes]
                   + [await self._one(f"MATCH (n:`{x}`) RETURN count(n)") for x in NOT_GRAPH if not x.isupper()])      # relationship types are upper case
        if (total := await self._one("MATCH (n) RETURN count(n)")) != held:
            problems.append(Problem("node_labels", f"{total} nodes, {held} in exactly one known label: some have none or two"))
        starts, candidates, edges = await self.starts(), [], [s.coll for s in streams if s.kind == EDGE]
        if "REFERS_TO" in edges and (unkeyed := await self._one(_UNKEYED_LINKS)):
            problems.append(Problem("link_reference", f"REFERS_TO: {unkeyed} relationships name no relation or part"))
            edges.remove("REFERS_TO")      # they have no PostgreSQL key to compare below
        for s in (s for s in streams if s.kind == EDGE):
            rel = edge_collection_to_relationship(s.coll)
            if (n := await self.count(s)) != sum(c for _, c in starts.get(rel, [])):
                problems.append(Problem("edge_start", f"{rel}: of {n} relationships, some start at a node no copied label holds"))
            if foreign := await self._one(_EDGE_FOREIGN.format(t=rel), org=org):
                problems.append(Problem("foreign_org", f"{rel}: {foreign} relationships name another org"))
            for label, _ in starts.get(rel, []) if s.coll in edges else []:
                candidates += [self.edge(s.coll, rec) for rec in await self._read(_PAIRS.format(l=label, t=rel))]
        for a, b in ((x, y) for x, y in combinations(edges, 2) if PG_EDGE_COLL.get(x, x) == PG_EDGE_COLL.get(y, y)):
            ta, tb = edge_collection_to_relationship(a), edge_collection_to_relationship(b)
            for label, _ in starts.get(ta, []):
                query = _CROSS.format(l=label, ta=ta, tb=tb)
                candidates += [self.edge(self._types[rec["rt"]], rec) for rec in await self._read(query, ta=ta, tb=tb)]
        return problems + collapsed(candidates)
