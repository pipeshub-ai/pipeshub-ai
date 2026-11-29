"""ArangoDB: several processes create the same membership and hierarchy edges at once, as a sync and the repository backfill (or two connector
replicas) do. An UPSERT on (_from, _to) can be missed by two writers at once, in separate processes and even inside stream transactions, and
both insert: the record is then listed twice. A new edge carries a key derived from its ends and kind (``deterministic_edge_key``), so the
second insert collides on the primary key and is retried. Without the key this test finds hundreds of duplicated pairs; with it, none.

Needs ARANGO_IT_URL (and ARANGO_IT_PASSWORD); the backend-matrix graph jobs set them."""
from __future__ import annotations

import asyncio
import multiprocessing
import time
import uuid

import pytest

from tests.integration.graph_db import arango_edge_race_support as support
from tests.integration.real_graph import ARANGO_PASSWORD
from tests.support import it_backends

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

DB = "edge_race_it"
PROCESSES = 4
EDGES = 400


async def _prepare() -> None:
    provider = support._provider(DB)
    assert await provider.connect()
    await provider.ensure_schema()
    await provider.disconnect()


@pytest.mark.parametrize("transaction", [False, True], ids=["no-transaction", "stream-transaction"])
@pytest.mark.parametrize("mode", ["mixed", "absent_belongs", "batch_nr"], ids=["sync-vs-backfill", "backfill-membership", "sync-hierarchy"])
def test_separate_processes_creating_the_same_edges_at_once_leave_one_of_each_arango(mode: str, transaction: bool,
                                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    url = it_backends.endpoint("ARANGO_IT_URL")
    monkeypatch.setenv("ARANGO_IT_URL", url)
    monkeypatch.setenv("ARANGO_IT_PASSWORD", ARANGO_PASSWORD)
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")
    asyncio.run(_prepare())
    tag = "race" + uuid.uuid4().hex[:8]
    ctx = multiprocessing.get_context("spawn")  # a fresh interpreter each: no connection or event loop is shared
    results = ctx.Queue()
    start_at = time.time() + 20  # the spawned interpreters import the application first; all then start together
    workers = [ctx.Process(target=support.worker, args=(DB, tag, EDGES, mode, True, transaction, start_at, results, i)) for i in range(PROCESSES)]
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=600)
        assert [w.exitcode for w in workers] == [0] * PROCESSES
        errors: dict[str, int] = {}
        for _ in workers:
            for kind, n in results.get(timeout=60).items():
                errors[kind] = errors.get(kind, 0) + n
        # A clash the retries gave up on (1200, 1210) is contention; any other error is a failed write the edge counts below would hide.
        assert not {k: n for k, n in errors.items() if k.startswith("other:")}, errors
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
            if worker.pid is not None:
                worker.join(timeout=30)
        results.close()
    graph = asyncio.run(support.count(DB, tag))
    for collection, found in graph.items():
        if found["pairs"]:
            assert found["duplicated_pairs"] == 0, (collection, found)
    assert sum(found["pairs"] for found in graph.values()) == EDGES  # every edge was written once by somebody
