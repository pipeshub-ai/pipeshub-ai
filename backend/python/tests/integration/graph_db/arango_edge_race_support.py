"""Workers for ``test_arango_edge_race_processes.py``: separate OS processes, each with its own ArangoDB provider, that start at one instant
and write the same edges one statement at a time, with the sync's writer (``batch_create_edges``), the backfill's (``create_edges_if_absent``),
or half of each, optionally one stream transaction per edge as a sync writes. Importable by a spawned process."""
from __future__ import annotations

import asyncio
import collections
import logging
import os
import time
from unittest.mock import AsyncMock, MagicMock


def _provider(db: str) -> object:
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    cs = MagicMock()
    cs.get_config = AsyncMock(return_value={"url": os.environ["ARANGO_IT_URL"], "username": "root",
                                            "password": os.environ["ARANGO_IT_PASSWORD"], "db": db})
    return ArangoHTTPProvider(logging.getLogger("edge-race"), cs)


def edges_for(tag: str, k: int, coll: str) -> list[dict]:
    out = []
    for i in range(k):
        if coll == "belongsTo":
            out.append({"from_id": f"{tag}-r{i}", "from_collection": "records", "to_id": f"{tag}-g", "to_collection": "recordGroups",
                        "createdAtTimestamp": 1, "updatedAtTimestamp": 1})
        else:
            out.append({"from_id": f"{tag}-g", "from_collection": "recordGroups", "to_id": f"{tag}-r{i}", "to_collection": "records",
                        "relationshipType": "PARENT_CHILD", "createdAtTimestamp": 1, "updatedAtTimestamp": 1})
    return out


def worker(db: str, tag: str, k: int, mode: str, keyed: bool, txn: bool, start_at: float, q: object, idx: int) -> None:
    async def run() -> None:
        logging.basicConfig(level=logging.CRITICAL)
        os.environ["GRAPH_SCHEMA_ENFORCEMENT"] = "off"
        g = _provider(db)
        assert await g.connect()
        if not keyed:
            g._keyed = lambda collection, edges: edges           # the key undone: random keys
        from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
        store = GraphDataStore(logging.getLogger("edge-race"), g)
        m = mode if mode != "mixed" else ("batch_belongs" if idx % 2 == 0 else "absent_belongs")
        coll = "belongsTo" if m.endswith("belongs") else "nodeRelations"
        es = edges_for(tag, k, coll)
        errs = collections.Counter()
        await asyncio.sleep(max(0.0, start_at - time.time()))  # every process starts writing at the same instant
        for e in es:
            try:
                if txn:
                    async with store.transaction() as tx:
                        if m.startswith("batch"):
                            await tx.batch_create_edges([e], coll)
                        else:
                            await tx.create_edges_if_absent([e], coll)
                elif m.startswith("batch"):
                    await g.batch_create_edges([e], coll)
                else:
                    await g.create_edges_if_absent([e], coll)
            except Exception as exc:
                s = str(exc)
                num = next((n for n in ("1200", "1210", "1202", "18") if f'"errorNum":{n}' in s.replace(" ", "")), "other")
                errs[f"{num}:{'transient' if g.is_transient_error(exc) else 'not-transient'}"] += 1
        await g.disconnect()
        q.put(dict(errs))
    asyncio.run(run())


async def count(db: str, tag: str) -> dict:
    g = _provider(db)
    assert await g.connect()
    out = {}
    for coll, key in (("belongsTo", "CONCAT(e._from,'|',e._to)"), ("nodeRelations", "CONCAT(e._from,'|',e._to,'|',e.relationshipType)")):
        rows = await g.http_client.execute_aql(
            f"FOR e IN @@c FILTER CONTAINS(e._from, @t) OR CONTAINS(e._to, @t) COLLECT x = {key} WITH COUNT INTO n RETURN n",
            {"@c": coll, "t": tag})
        out[coll] = {"pairs": len(rows), "duplicated_pairs": sum(1 for n in rows if n > 1), "edges": sum(rows)}
    await g.disconnect()
    return out
