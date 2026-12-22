"""Writes a world through the product's own bulk write paths and checks the stores against its manifest.

  graph   : IGraphDBProvider.batch_upsert_nodes / batch_create_edges / batch_upsert_node_relations (code links)
  vectors : IVectorDBService.upsert_points

so the rows are exactly those the services write: no COPY, no equivalence argument. Every write is an upsert, so a chunk cut short
is simply written again. Writes run bound to the world's org (``for_org``), as a job of that org.
"""
from __future__ import annotations

import asyncio
import collections
import dataclasses
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.core.org_context import for_org

from .manifest import Manifest, assemble, chunk_facts
from .world import (
    Chunk,
    World,
    WorldSpec,
    gen_chunk,
    point_plan,
    struct_rows,
    vector_batches,
)

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.vector_db.interface.vector_db import IVectorDBService

NODE_BATCH, EDGE_BATCH, POINT_BATCH = 5000, 20000, 500
COLLECTION = "records"


@dataclass
class Stores:
    graph: IGraphDBProvider | None      # None: plan only (generate and hash, write nothing)
    vectors: IVectorDBService | None = None
    close: Any = None

    @classmethod
    async def from_env(cls, *, vectors: bool = True, pool_max: int = 4) -> Stores:
        """The PostgreSQL graph on the connectors login (PG_CORE_URL, PG_POOLER) and pgvector as the services configure it
        (PGVECTOR_DSN, PGVECTOR_JOBS_DSN, PGVECTOR_POOLER, PGVECTOR_PLACEMENT; own_leaf needs the placement worker running)."""
        from app.core.db import DbConfig, KernelDB
        from app.services.graph_db.postgres.provider import PostgresGraphProvider
        db = KernelDB(dataclasses.replace(DbConfig.from_env("connectors"), pool_max=pool_max))
        await db.start()
        vdb = None
        if vectors:
            from app.services.vector_db.pgvector.config import PgVectorConfig
            from app.services.vector_db.pgvector.pgvector import PgVectorService
            vdb = await PgVectorService.create(PgVectorConfig.from_dict({"pool_max": pool_max}))

        async def close() -> None:
            if vdb is not None:
                await vdb.disconnect()
            await db.close()
        return cls(PostgresGraphProvider(logging.getLogger("worldgen"), db), vdb, close)


async def _graph(p: IGraphDBProvider, rows_by_coll: dict[str, list[dict]], nodes: bool) -> None:
    for coll, rows in rows_by_coll.items():
        size = NODE_BATCH if nodes else EDGE_BATCH
        for i in range(0, len(rows), size):
            part = rows[i:i + size]
            await (p.batch_upsert_nodes(part, coll) if nodes else p.batch_create_edges(part, coll))


async def write_struct(w: World, stores: Stores) -> None:
    """The org's shared structure: org, apps, users, groups (nested), record groups, memberships, grants."""
    if stores.graph is None:
        return
    nodes, edges = struct_rows(w)
    with for_org(w.oid, job="worldgen"):
        await _graph(stores.graph, nodes, nodes=True)
        await _graph(stores.graph, edges, nodes=False)


async def write_chunk(w: World, c: Chunk, stores: Stores) -> dict:
    """Generates one chunk, writes it, and returns its manifest facts."""
    from app.services.vector_db.models import SparseVector, VectorPoint
    g = gen_chunk(w, c)
    plan = point_plan(w, c, g["indexed"])
    if stores.graph is not None:
        with for_org(w.oid, job="worldgen"):
            await _graph(stores.graph, g["nodes"], nodes=True)
            await _graph(stores.graph, g["edges"], nodes=False)
            for i in range(0, len(g["links"]), EDGE_BATCH):
                await stores.graph.batch_upsert_node_relations(g["links"][i:i + EDGE_BATCH])
            if stores.vectors is not None and plan:
                rg_ids = [c.rg] if c.kind != "kb" else []
                for vecs, rows in vector_batches(w, c, plan, POINT_BATCH):
                    await stores.vectors.upsert_points(COLLECTION, [
                        VectorPoint(id=r["id"], dense_vector=vecs[k].tolist(), sparse_vector=SparseVector(r["idx"], r["w"]),
                                    payload={"page_content": r["text"], "metadata": {"orgId": w.oid, "virtualRecordId": r["vrid"], "blockId": r["block"]},
                                             "connectorIds": [c.app], "recordGroupIds": rg_ids, "rootRecordGroupIds": rg_ids})
                        for k, r in enumerate(rows)])
    return chunk_facts(c, g, len(plan))


async def build(spec: WorldSpec, stores: Stores, *, sample_records: int = 600, sample_chunks: int = 12) -> Manifest:
    """Builds the world of ``spec`` into ``stores`` in this process, one chunk at a time, and returns its manifest.
    With ``Stores(None)`` nothing is written: the manifest is the same, so a plan can be checked without a database."""
    w = World(spec)
    await write_struct(w, stores)
    facts = {c.name: await write_chunk(w, c, stores) for c in sorted(w.chunks, key=lambda c: -c.n)}
    return assemble(w, facts, sample_records=sample_records, sample_chunks=sample_chunks)


async def verify(m: Manifest, graph: IGraphDBProvider, *, batch: int = 500) -> dict:
    """The product's access check on every sampled viewer x record pair against the manifest's oracle facts, and the refusal probe.

    over_admit: the store admits, the oracle denies (an over-share; must be 0). under_admit: the oracle admits, the store denies (recall loss).
    isolation.admitted: records of this org admitted to a caller bound to an org that was never built (must be 0)."""
    ids = [p[0] for p in m.access["records"]]
    report: collections.Counter = collections.Counter()
    examples: list[dict] = []
    for vi, v in enumerate(m.viewers):
        want = set(m.access["admitted"][v["key"]])
        with for_org(m.org_id, job="worldgen-verify"):
            # one viewer in four runs without the precomputed gate (the path a cold request takes)
            access = await graph.get_knowledge_hub_access_v3(v["key"], m.org_id) if vi % 4 != 3 else None
            got: set[str] = set()
            for i in range(0, len(ids), batch):
                res = await graph.check_access(v["key"], m.org_id, node_ids=ids[i:i + batch], access=access)
                got |= set(res.node_ids) - set(res.placeholder_ids)
        for rid in ids:
            w, d = rid in want, rid in got
            report["pairs"] += 1
            report["oracle_admits"] += w
            report["db_admits"] += d
            if w != d:
                report["over_admit" if d else "under_admit"] += 1
                if len(examples) < 20:
                    examples.append({"viewer": v["key"], "record": rid, "class": "over_admit" if d else "under_admit"})
    iso: collections.Counter = collections.Counter()
    foreign = m.access["foreign_org"]
    for v in m.viewers[:6]:
        with for_org(foreign, job="worldgen-verify"):
            try:
                res = await graph.check_access(v["key"], foreign, node_ids=ids[:400], access=None)
            except Exception as e:          # a refusal is a pass; it is counted by class, never by its text
                iso[f"refused:{type(e).__name__}"] += 1
                continue
        iso["pairs"] += len(ids[:400])
        iso["admitted"] += len(set(res.node_ids) - set(res.placeholder_ids))
    return {"over_admit": 0, "under_admit": 0, **report, "examples": examples, "isolation": {"admitted": 0, **iso}}


def passed(report: dict) -> bool:
    return report["over_admit"] == 0 and report["under_admit"] == 0 and report["isolation"]["admitted"] == 0 and report["pairs"] > 0


# ---- a worker process of the command line's pool (spawned: it opens its own stores) -------------------------------------------

_W: dict = {}


def pool_setup(vectors: bool) -> None:
    logging.disable(logging.WARNING)
    _W["loop"] = asyncio.new_event_loop()
    asyncio.set_event_loop(_W["loop"])
    _W["stores"] = _W["loop"].run_until_complete(Stores.from_env(vectors=vectors))


def pool_task(arg: tuple[WorldSpec, str | None]) -> dict:
    """Writes the structure (name None) or one chunk of the world of ``spec``."""
    spec, name = arg
    w = World(spec)
    t0 = time.time()
    if name is None:
        _W["loop"].run_until_complete(write_struct(w, _W["stores"]))
        return {"chunk": None, "t": time.time() - t0}
    facts = _W["loop"].run_until_complete(write_chunk(w, w.chunk(name), _W["stores"]))
    return {"chunk": name, "t": time.time() - t0, "facts": facts}
