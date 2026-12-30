"""Write rate of the record index's document v2 writers (PostgreSQL, OpenSearch) and PostgreSQL's keyword terms filters.

``writes``: loads ``--docs`` documents of one org through the writer, then has ``--writers`` concurrent page writers
(pages of 100, as the projector's) rewrite random pages at higher fences for ``--seconds``. An event is one document a
call answered written; superseded and unproven are counted apart. Run once with ``--writers 1`` and once with 16.

``terms`` (PostgreSQL only): fills ``retrieval.record_index_v2`` with ``--rows`` rows of one org by SQL, then times
``attr_kw && $terms`` counts of 1,000 and 10,000 terms warm (p50, p95 over ``--repeat`` runs) and checks each against
a sequential scan. ``--variant`` changes the indexes first: ``default`` (the migration's), ``fastupdate_on`` (the GIN
pending list on), ``path_ops`` (plus ``jsonb_path_ops`` on ``attrs``); ``load_s`` is the time of the fill with them.

    python tests/perf/bench_record_index_v2.py writes --store pgvector --pg-admin <dsn> --pg-indexing <dsn> --writers 16
    python tests/perf/bench_record_index_v2.py writes --store opensearch --os-host 127.0.0.1 --os-port 9200 --writers 16
    python tests/perf/bench_record_index_v2.py terms --pg-admin <dsn> --rows 1000000 --variant default

Prints one JSON line per measurement, with the host's load average. Not collected by pytest.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import statistics
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from app.services.vector_db.record_index import (
    IndexDocumentV2,
    empty_attribute_part,
    fence_of,
    stale_marker_scope,
)

PAGE = 100
KEYS = [f"k{i:02d}" for i in range(20)]


def document(org: str, rid: str, rev: int, rng: random.Random, epoch: int = 0) -> IndexDocumentV2:
    kw = sorted({f"{k}=v{rng.randint(0, 50)}" for k in rng.sample(KEYS, 8)} | {f"ref=x{rng.randint(0, 199_999)}"})
    part = empty_attribute_part() | {
        "fence": fence_of(epoch, rev), "attrRev": rev, "projEpoch": epoch, "schemaVersion": 2, "slotGen": 0,
        "doc_hash": f"{rid}:{rev}", "recordType": "TICKET", "recordGroupId": "g1", "attr_kw": kw,
        "attr_num": [{"k": "points", "v": rng.randint(0, 100)}], "attr_date": [{"k": "due", "v": 1_700_000_000_000 + rev}],
        "attr_present": sorted({t.split("=", 1)[0] for t in kw} | {"points", "due"}), "attr_unknown": [], "attr_draft": [],
        "attr_extracted": [], "attr_corrected": [], "ctx_kw": ["TICKET"], "conv_kw": [], "virtualRecordId": f"v-{rid}",
        "textIndexed": rev % 2 == 0, "tombstone": False,
    }
    return IndexDocumentV2(org, rid, "c1", part)


async def writer_for(args: argparse.Namespace):  # noqa: ANN201
    if args.store == "pgvector":
        from app.services.vector_db.pgvector.config import PgVectorConfig
        from app.services.vector_db.pgvector.pgvector import PgVectorService

        svc = await PgVectorService.create(PgVectorConfig(dsn=args.pg_indexing, jobs_dsn=args.pg_indexing,
                                                          pool_max=max(4, args.writers + 2), placement="none"))
    else:
        from app.services.vector_db.opensearch.config import OpenSearchConfig
        from app.services.vector_db.opensearch.opensearch import OpenSearchService

        svc = OpenSearchService(OpenSearchConfig(host=args.os_host, port=args.os_port, username="admin", password="admin",
                                                 use_ssl=False, verify_certs=False))
        await svc.connect()
    w = svc.record_index_writer()
    assert (await w.ensure_collection()).ok
    return svc, w


async def writes(args: argparse.Namespace) -> None:
    svc, w = await writer_for(args)
    org, rng = args.org or uuid.uuid4().hex[:24], random.Random(7)
    ids = [f"r{i:08d}" for i in range(args.docs)]
    rev = dict.fromkeys(ids, 1)
    started = time.monotonic()
    sem = asyncio.Semaphore(16)

    async def load(chunk: list[str]) -> None:
        async with sem:
            await w.upsert_attributes_fenced([document(org, rid, 1, rng) for rid in chunk], insert_scope=stale_marker_scope)

    if not args.skip_load:
        await asyncio.gather(*(load(ids[i:i + 500]) for i in range(0, len(ids), 500)))
    load_s = time.monotonic() - started
    counts = {"written": 0, "superseded": 0, "unproven": 0}
    stop = time.monotonic() + args.seconds

    async def page_writer() -> None:
        while time.monotonic() < stop:
            page = rng.sample(ids, PAGE)
            docs = []
            for rid in page:
                rev[rid] += 1
                docs.append(document(org, rid, rev[rid], rng, args.epoch))
            out = await w.upsert_attributes_fenced(docs, insert_scope=stale_marker_scope)
            counts["written"] += len(out.written)
            counts["superseded"] += len(out.superseded)
            counts["unproven"] += len(out.unproven)

    t0 = time.monotonic()
    await asyncio.gather(*(page_writer() for _ in range(args.writers)))
    elapsed = time.monotonic() - t0
    print(json.dumps({"bench": "writes", "store": args.store, "docs": args.docs, "writers": args.writers,
                      "load_s": round(load_s, 1), "load_events_per_s": round(args.docs / load_s, 1) if load_s and not args.skip_load else None,
                      "events_per_s": round(counts["written"] / elapsed, 1), **counts, "seconds": round(elapsed, 1),
                      "loadavg": os.getloadavg(), "org": org}), flush=True)
    await svc.disconnect()


_FILL = """
INSERT INTO retrieval.record_index_v2 (org_id, record_id, connector_id, fence, doc_hash, tombstone, attr_kw, attr_present, attrs, part, scope)
SELECT $1, 'r' || lpad(g::text, 8, '0'), 'c1', g, 'h' || g, false, kw, pr,
       jsonb_build_object('k', (SELECT jsonb_object_agg(split_part(t, '=', 1), jsonb_build_array(split_part(t, '=', 2))) FROM unnest(kw) t)),
       '{}'::jsonb, '{}'::jsonb
FROM (SELECT g,
        ARRAY(SELECT 'k' || lpad(((g * 7 + j * 13) % 20)::text, 2, '0') || '=v' || ((g * 31 + j) % 51) FROM generate_series(1, 8) j)
          || ARRAY['ref=x' || ((g * 2654435761::bigint) % 200000)] AS kw,
        ARRAY(SELECT DISTINCT 'k' || lpad(((g * 7 + j * 13) % 20)::text, 2, '0') FROM generate_series(1, 8) j) || ARRAY['ref'] AS pr
      FROM generate_series($2::int, $3::int) g) s
"""


def _expected(rows: int, values: set[int]) -> int:
    """The fill's own rule for each row's ref value: exact, without a scan."""
    return sum(1 for g in range(1, rows + 1) if (g * 2654435761) % 200_000 in values)


async def terms(args: argparse.Namespace) -> None:
    import asyncpg

    org = "b" * 24
    conn = await asyncpg.connect(args.pg_admin)
    await conn.execute("DROP INDEX IF EXISTS retrieval.record_index_v2_attrs_path_ops")
    await conn.execute("ALTER INDEX retrieval.record_index_v2_attr_kw SET (fastupdate = off)")
    if args.variant == "fastupdate_on":
        await conn.execute("ALTER INDEX retrieval.record_index_v2_attr_kw SET (fastupdate = on)")
    if args.variant == "path_ops":
        await conn.execute("CREATE INDEX record_index_v2_attrs_path_ops ON retrieval.record_index_v2 USING gin (attrs jsonb_path_ops)")
    load_s = None
    if not args.reuse:
        await conn.execute("DELETE FROM retrieval.record_index_v2 WHERE org_id = $1", org)
        await conn.execute("VACUUM retrieval.record_index_v2")
        t0 = time.monotonic()
        step = 50_000
        for lo in range(1, args.rows + 1, step):
            await conn.execute(_FILL, org, lo, min(lo + step - 1, args.rows))
        load_s = round(time.monotonic() - t0, 1)
        await conn.execute("VACUUM ANALYZE retrieval.record_index_v2")
    size = await conn.fetchval("SELECT pg_total_relation_size('retrieval.record_index_v2')")
    rng = random.Random(3)
    sql = "SELECT count(*) FROM retrieval.record_index_v2 WHERE org_id = $1 AND attr_kw && $2::text[]"
    for n in (1_000, 10_000):
        picked = rng.sample(range(200_000), n)
        values = [f"ref=x{v}" for v in picked]
        expected = _expected(args.rows, set(picked))
        plan = json.loads(await conn.fetchval("EXPLAIN (FORMAT JSON) " + sql, org, values))[0]["Plan"]
        chosen = []
        node = plan
        while True:
            chosen.append(node["Node Type"])
            if not node.get("Plans"):
                break
            node = node["Plans"][0]
        estimate = node.get("Plan Rows")
        times, got = [], None
        for i in range(args.repeat + 1):
            async with conn.transaction():
                # The planner prices an overlap with thousands of rare terms as most of the table and scans it; the
                # GIN bitmap is what a reader must get.
                await conn.execute("SET LOCAL enable_seqscan = off")
                t = time.monotonic()
                got = await conn.fetchval(sql, org, values)
                if i:
                    times.append((time.monotonic() - t) * 1000)
        times.sort()
        print(json.dumps({"bench": "terms", "variant": args.variant, "rows": args.rows, "terms": n, "count": got,
                          "exact": got == expected, "expected": expected, "p50_ms": round(statistics.median(times), 1),
                          "p95_ms": round(times[int(0.95 * (len(times) - 1))], 1), "planner_choice": chosen,
                          "planner_estimate_rows": estimate, "load_s": load_s, "table_bytes": size,
                          "loadavg": os.getloadavg()}), flush=True)
    await conn.close()


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("bench", choices=["writes", "terms"])
    p.add_argument("--store", choices=["pgvector", "opensearch"], default="pgvector")
    p.add_argument("--pg-admin")
    p.add_argument("--pg-indexing")
    p.add_argument("--os-host", default="127.0.0.1")
    p.add_argument("--os-port", type=int, default=9200)
    p.add_argument("--docs", type=int, default=200_000)
    p.add_argument("--writers", type=int, default=16)
    p.add_argument("--seconds", type=float, default=60)
    p.add_argument("--org")
    p.add_argument("--skip-load", action="store_true")
    p.add_argument("--epoch", type=int, default=0, help="projection epoch of the rewrites: raise it to rewrite a loaded org again")
    p.add_argument("--reuse", action="store_true", help="terms: keep the rows a previous run filled")
    p.add_argument("--rows", type=int, default=1_000_000)
    p.add_argument("--repeat", type=int, default=20)
    p.add_argument("--variant", choices=["default", "fastupdate_on", "path_ops"], default="default")
    args = p.parse_args()
    asyncio.run(writes(args) if args.bench == "writes" else terms(args))


if __name__ == "__main__":
    main()
