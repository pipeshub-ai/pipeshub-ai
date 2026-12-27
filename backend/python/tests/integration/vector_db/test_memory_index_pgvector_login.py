"""The harness worker's memory projector writes and searches memory on pgvector with the login the worker is started with.

The login comes from ``deployment/process_monitor.sh`` itself (the worker's start line, run in bash), so the test follows what a
Compose install ships. The worker runs as the connectors role, which may not call the vector store's write functions (an org's first
space, its leaf request, a collection's stamp: one writer role each, indexing); its pgvector store must take the indexing login.

The throwaway cluster of tests/integration/db (KERNEL_TEST_PG_BINS, KERNEL_TEST_PGBOUNCER), as the other pgvector suites use.
"""
from __future__ import annotations

import pathlib
import re
import subprocess

import pytest

from app.core.org_context import for_org
from app.modules.memory_index.search import MemorySearch, SearchOutcome
from tests.integration.db.conftest import cluster, env, make  # noqa: F401  (fixtures)
from tests.support.memory_index_contract import PERSON, World, logger

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

SCRIPT = pathlib.Path(__file__).resolve().parents[5] / "deployment" / "process_monitor.sh"
LOGINS = {"connectors": "postgresql://pipeshub_connectors_login@db/x", "indexing": "postgresql://pipeshub_indexing_login@db/x",
          "query": "postgresql://pipeshub_query_login@db/x"}


def _worker_vector_login() -> str:
    """The service whose login the harness worker's PGVECTOR_DSN holds, given every service its own login (the Compose layout)."""
    text = SCRIPT.read_text()
    functions = "".join(re.findall(r"^\w+\(\) \{\n.*?^\}\n", text, re.S | re.M))
    hide = re.search(r"^export -n PG_CORE_QUERY_URL .*$", text, re.M)
    start = re.search(r"^\s*\((.*?); PIPESHUB_SERVICE=harness exec python -m app\.harness_main\) &$", text, re.M)
    assert hide and start, "the export -n line or the harness worker's start line not found in process_monitor.sh"
    shell_env = {"PATH": "/usr/bin:/bin", **{f"PG_CORE_{s.upper()}_URL": url for s, url in LOGINS.items()}}
    out = subprocess.run(["bash", "-c", f'{functions}\n{hide.group(0)}\n({start.group(1)}; printf "%s" "$PGVECTOR_DSN")'],
                         env=shell_env, capture_output=True, text=True, check=True).stdout
    [svc] = [s for s, url in LOGINS.items() if url == out]
    return svc


async def test_the_harness_workers_login_writes_and_searches_memory_on_pgvector(env) -> None:  # noqa: F811
    from app.services.vector_db.pgvector.config import PgVectorConfig
    from app.services.vector_db.pgvector.pgvector import PgVectorService

    port = env.start_bouncer()
    login = _worker_vector_login()
    svc = await PgVectorService.create(
        PgVectorConfig(dsn=env.dsn(login, port), jobs_dsn=env.dsn("jobs", port), pool_max=4, placement="none"),
    )
    world = World(svc, "pgvector")
    try:
        # an org's first write: its space, the collection's stamp, the points with their text and postings
        world.authority.put(world.org, world.item(PERSON, 1))
        await world.run(world.projector().catch_up(world.org, PERSON))
        assert await world.held(PERSON) == {"item-1": "v1"}
        with for_org(world.org, job="test"):
            await svc.make_searchable(world.index.collection)
            answer = await MemorySearch(world.index, world.embedder, logger, world.sparse).search(  # type: ignore[arg-type]
                world.org, PERSON, "line 1", authority_seq=world.authority.head(world.org, PERSON))
            # the default placement asks for the org's leaf before its first write
            assert await svc._db.run(lambda tx: tx.fetchval("SELECT requested FROM retrieval.org_leaf_request()"),
                                     write=True, idempotent=True, custom_plan=True) is True
        assert answer.outcome is SearchOutcome.RESULTS
        assert {part.hit.part_id for part in answer.items} == {"item-1"}
    finally:
        await world.drop()
        await svc.disconnect()
