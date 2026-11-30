"""The memory-heavy load shape of neo4j_memory_test.sh (``unwind``) for a store that is already running (QA-N1a-46).

    python -I pool-load.py <bolt uri> <rounds>

Large UNWIND writes under a three-level tree from four writers, then ``rounds`` of concurrent knowledge-hub style walks with
DISTINCT / ORDER BY / collect and a big sort. A statement the server refuses because of the per-transaction cap or the transaction
pool is counted as ``refused`` (that is the design: the heavy statement is refused, the server keeps running); any other error is
counted by type. Prints ``LOAD writes=<s> reads=<s> ok=<n> refused=<n> errors=<n>`` and exits 0, 1 when an error that is not a
refusal happened. The memory facts (Full GCs, GC share, kills) are judged by the caller, from the store's own GC log.
"""

from __future__ import annotations

import collections
import sys
import threading
import time

from neo4j import GraphDatabase

REFUSAL = ("MemoryLimitExceeded", "transaction.max", "MemoryPoolOutOfMemory", "memory.transaction", "threshold reached")


def main() -> int:
    uri, rounds = sys.argv[1], int(sys.argv[2])
    driver = GraphDatabase.driver(uri, auth=("neo4j", "ensure-it-pass"), max_connection_pool_size=64)
    out: collections.Counter[str] = collections.Counter()
    lock = threading.Lock()

    def run(query: str) -> None:
        try:
            with driver.session() as session:
                session.run(query).consume()
            kind = "ok"
        except Exception as exc:  # noqa: BLE001
            kind = "refused" if any(w in str(exc) for w in REFUSAL) else f"error:{type(exc).__name__}:{str(exc)[:100]}"
        with lock:
            out[kind] += 1

    def parallel(queries: list[str]) -> None:
        threads = [threading.Thread(target=run, args=(q,)) for q in queries]
        [t.start() for t in threads]
        [t.join() for t in threads]

    start = time.time()
    run("UNWIND range(1, 50) AS g MERGE (:QAG {id: g})")
    run("MATCH (g:QAG) UNWIND range(1, 20) AS f MERGE (:QAF {id: g.id * 100 + f})-[:IN]->(g)")
    run("CREATE INDEX qaf_id IF NOT EXISTS FOR (n:QAF) ON (n.id)")

    def writer(w: int) -> None:
        for i in range(30):
            run(
                f"UNWIND range(1, 25000) AS i WITH i, ({w} * 100 + {i}) * 25000 + i AS k MATCH (f:QAF {{id: (k % 50 + 1) * 100 + (k % 20) + 1}}) "
                "CREATE (:QAT {id: k, s: reduce(a = '', x IN range(1, 40) | a + 'abcdefghij') + toString(k)})-[:IN]->(f)"
            )

    writers = [threading.Thread(target=writer, args=(w,)) for w in (1, 2, 3, 4)]
    [t.start() for t in writers]
    [t.join() for t in writers]
    mid = time.time()
    for _ in range(rounds):
        queries = [
            f"MATCH (g:QAG {{id: {p}}})<-[:IN*1..3]-(n) WITH DISTINCT n ORDER BY n.id DESC WITH collect({{id: n.id, s: n.s}}) AS rows RETURN size(rows)"
            for p in range(1, 7)
        ]
        queries += ["MATCH (n:QAT) WITH n ORDER BY n.s DESC LIMIT 200000 RETURN count(*)", "MATCH (n:QAT) WHERE n.id % 7 = 0 WITH collect(n.s) AS a RETURN size(a)"]
        parallel(queries)
    errors = sum(v for k, v in out.items() if k.startswith("error"))
    print(f"LOAD writes={mid - start:.0f}s reads={time.time() - mid:.0f}s ok={out['ok']} refused={out['refused']} errors={errors} {dict(out) if errors else ''}", flush=True)
    driver.close()
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
