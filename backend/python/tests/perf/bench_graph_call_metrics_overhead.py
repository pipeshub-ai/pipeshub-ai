# ruff: noqa: ANN201, ANN202, RUF100
"""CPU the graph call metrics cost per call, on a real store, against a budget. Not collected by pytest.

32 records at once each read one document through the provider, metrics on and off in interleaved blocks. The verdict is on the median of
every block over all attempts (never "any attempt passes"): the metrics may add at most ``--max-relative`` of the graph call's own CPU and at
most ``--max-absolute-us`` microseconds per call. One JSON line per run goes to ``--history`` (appended), so a drift shows over weeks.

  python tests/perf/bench_graph_call_metrics_overhead.py neo4j --attempts 3 --pairs 8 --history overhead-history.jsonl

Environment: NEO4J_IT_URI / NEO4J_IT_PASSWORD or ARANGO_IT_URL / ARANGO_IT_PASSWORD. Exit status 1 when the budget is broken.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import statistics
import sys
import time
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.support.graph_call_overhead import measure_overhead

PEOPLE = CollectionNames.PEOPLE.value


async def connect(store: str):
    log = logging.getLogger("bench_graph_call_metrics")
    if store == "neo4j":
        os.environ.update(NEO4J_URI=os.environ["NEO4J_IT_URI"], NEO4J_USERNAME="neo4j", NEO4J_DATABASE="neo4j",
                          NEO4J_PASSWORD=os.environ.get("NEO4J_IT_PASSWORD", "ensure-it-pass"))
        provider = Neo4jProvider(log, MagicMock())
    else:
        config = MagicMock()
        config.get_config = AsyncMock(return_value={"url": os.environ["ARANGO_IT_URL"], "username": "root", "db": "graph_call_bench",
                                                     "password": os.environ.get("ARANGO_IT_PASSWORD", "ensure-it-pass")})
        provider = ArangoHTTPProvider(log, config)
    if not await provider.connect():
        raise SystemExit(f"cannot connect to {store}")
    await provider.ensure_schema()
    return provider


async def main(args: argparse.Namespace) -> int:
    provider = await connect(args.store)
    key = f"gcm-bench-{uuid.uuid4().hex[:8]}"
    seeded = await provider.batch_upsert_nodes([{"_key": key, "orgId": "bench", "email": f"{key}@example.com", "fullName": "B",
                                                  "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "sourceKey": key}], PEOPLE)
    if seeded is False:  # the ArangoDB write answers False on failure; the Neo4j one answers None on success
        raise SystemExit("cannot seed the benchmark document")
    if not await provider.get_document(key, PEOPLE, raise_on_error=True):
        raise SystemExit("the benchmark document is not there after the seed")
    pairs: list[tuple[float, float]] = []
    for attempt in range(args.attempts):
        pairs += await measure_overhead(lambda: provider.get_document(key, PEOPLE, raise_on_error=True), key, pairs=args.pairs)
        print(f"attempt {attempt + 1}: {len(pairs)} block pairs so far", file=sys.stderr)
    await provider.disconnect()
    on = statistics.median(p[0] for p in pairs)
    off = statistics.median(p[1] for p in pairs)
    delta = on - off
    relative = delta / off if off else float("inf")
    ok = delta <= args.max_absolute_us and relative <= args.max_relative
    row = {"ts": round(time.time()), "store": args.store, "on_us": round(on, 1), "off_us": round(off, 1), "delta_us": round(delta, 1),
           "relative": round(relative, 3), "blocks": len(pairs), "max_absolute_us": args.max_absolute_us,
           "max_relative": args.max_relative, "ok": ok}
    print(json.dumps(row))
    if args.history:
        with open(args.history, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    return 0 if ok else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("store", choices=["neo4j", "arango"])
    parser.add_argument("--attempts", type=int, default=3)
    parser.add_argument("--pairs", type=int, default=8)
    parser.add_argument("--max-relative", type=float, default=0.25)
    parser.add_argument("--max-absolute-us", type=float, default=75.0)
    parser.add_argument("--history", default="")
    sys.exit(asyncio.run(main(parser.parse_args())))
