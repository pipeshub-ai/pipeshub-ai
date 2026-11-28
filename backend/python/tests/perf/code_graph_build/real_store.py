"""The replayed repo in a real Neo4j: seed it, then run the production build against it and watch the server.

    NEO4J_URI=bolt://127.0.0.1:<port> NEO4J_USERNAME=neo4j NEO4J_PASSWORD=... NEO4J_DATABASE=neo4j \
      python -m tests.perf.code_graph_build.real_store load  --db corpus.db --files N
      python -m tests.perf.code_graph_build.real_store build --db corpus.db --files N

``build`` polls ``SHOW TRANSACTIONS`` while the build runs and reports, per statement kind, the most memory any
one transaction held (``allocatedBytes``) and how long it ran: the figures to set against the server's
per-transaction cap.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import time
from unittest.mock import MagicMock

from app.config.constants.arangodb import CollectionNames
from app.models.entities import RecordType
from app.modules.code_graph import edge_builder as eb
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider, collection_to_label
from tests.perf.code_graph_build.measure import rss_mb
from tests.perf.code_graph_build.replay import GROUP, ORG, ReplayProvider

CHUNK = 500


async def connect() -> Neo4jProvider:
    provider = Neo4jProvider(logging.getLogger("g43"), MagicMock())
    assert await provider.connect()
    await provider.ensure_schema()
    return provider


async def load(db: str, files: int) -> None:
    src = ReplayProvider(db, files)
    graph = await connect()
    rec, cf = collection_to_label(CollectionNames.RECORDS.value), collection_to_label(CollectionNames.CODE_FILES.value)
    started = time.monotonic()
    rows = src.db.execute("SELECT record_id, path, referenced FROM files WHERE rowid<=?", (src.max_rowid,)).fetchall()
    for i in range(0, len(rows), CHUNK):
        part = [{"id": r, "path": p, "ref": json.loads(x)} for r, p, x in rows[i:i + CHUNK]]
        await graph.client.execute_query(
            f"UNWIND $rows AS r MERGE (n:{rec} {{id: r.id}}) SET n.orgId=$org, n.recordGroupId=$grp, "
            f"n.recordType=$rt, n.recordName=r.path, n.indexingStatus='COMPLETED' "
            f"MERGE (c:{cf} {{id: r.id}}) SET c.filePath=r.path, c.referencedNames=r.ref",
            parameters={"rows": part, "org": ORG, "grp": GROUP, "rt": RecordType.CODE_FILE.value})
    n = 0
    cur = src.db.execute("SELECT doc FROM blocks WHERE record_id IN (SELECT record_id FROM files WHERE rowid<=?)",
                         (src.max_rowid,))
    while True:
        part = [json.loads(d) for (d,) in cur.fetchmany(CHUNK)]
        if not part:
            break
        for d in part:
            d["id"] = d.pop("_key")
        await graph.batch_upsert_nodes(part, CollectionNames.BLOCKS.value)
        n += len(part)
        if n % 50000 < CHUNK:
            print(f"loaded {n} blocks {time.monotonic() - started:.0f}s", flush=True)
    print(f"LOADED files={len(rows)} blocks={n} secs={time.monotonic() - started:.0f}")


async def build(db: str, files: int) -> None:
    src = ReplayProvider(db, files)
    graph = await connect()
    eb.MAX_BLOCKS_PER_BUILD = 10**9
    seen: dict[str, dict] = {}
    stop = False

    async def poll() -> None:
        while not stop:
            try:
                rows = await graph.client.execute_query("SHOW TRANSACTIONS YIELD currentQuery, currentQueryAllocatedBytes, estimatedUsedHeapMemory, elapsedTime")
                for r in rows or []:
                    if (r["currentQuery"] or "").startswith("SHOW TRANSACTIONS"):
                        continue
                    q = re.sub(r"\s+", " ", r["currentQuery"] or "")[:90]
                    s = seen.setdefault(q, {"max_alloc_mb": 0.0, "max_ms": 0})
                    s["max_alloc_mb"] = max(s["max_alloc_mb"], max(r["currentQueryAllocatedBytes"] or 0, r["estimatedUsedHeapMemory"] or 0) / 1e6)
                    el = r["elapsedTime"]
                    s["max_ms"] = max(s["max_ms"], int(getattr(el, "nanoseconds", 0) / 1e6) if el is not None else 0)
            except Exception as exc:  # the poller must never end the build
                seen.setdefault("poll-error", {"err": repr(exc)[:200]})
            await asyncio.sleep(0.15)

    poller = asyncio.create_task(poll())
    from app.core import org_context
    ctx = org_context.for_org(ORG, job="g43-bench")
    ctx.__enter__()
    base = rss_mb()
    t0 = time.monotonic()
    err = None
    res = None
    try:
        res = await eb.build_code_graph_edges(graph_provider=graph, org_id=ORG, record_group_id=GROUP, facts_source=src)
    except Exception as exc:
        err = repr(exc)[:300]
    wall = time.monotonic() - t0
    ctx.__exit__(None, None, None)
    stop = True
    await poller
    peak_kb = int([line for line in open("/proc/self/status") if line.startswith("VmHWM")][0].split()[1])
    print("RESULT " + json.dumps({
        "files": files, "error": err, "wall_s": round(wall, 1), "peak_rss_mb": round(peak_kb / 1024),
        "base_rss_mb": round(base), "result": res.as_log_fields() if res else None,
        "statements": sorted(seen.items(), key=lambda kv: -kv[1].get("max_alloc_mb", 0))[:12]}))


if __name__ == "__main__":
    mode, args = sys.argv[1], sys.argv[2:]
    db = args[args.index("--db") + 1]
    files = int(args[args.index("--files") + 1])
    asyncio.run({"load": load, "build": build}[mode](db, files))
