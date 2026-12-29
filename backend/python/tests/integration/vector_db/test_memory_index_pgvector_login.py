"""The harness worker's memory projector writes and searches memory on pgvector with the login the worker is started with.

The login comes from ``deployment/process_monitor.sh`` itself (the worker's start line, run in bash), so the test follows what a
Compose install ships. The worker runs as the connectors role, which may not call the vector store's write functions (an org's first
space, its leaf request, a collection's stamp: one writer role each, indexing); its pgvector store must take the indexing login.

The throwaway cluster of tests/integration/db (KERNEL_TEST_PG_BINS, KERNEL_TEST_PGBOUNCER), as the other pgvector suites use.
"""
from __future__ import annotations

import json
import pathlib
import re
import subprocess
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest

from app.core.org_context import for_org
from app.modules.memory_index.search import MemorySearch, SearchOutcome
from tests.integration.db.conftest import cluster, env, make  # noqa: F401  (fixtures)
from tests.support.memory_index_contract import PERSON, World, logger

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

SCRIPT = pathlib.Path(__file__).resolve().parents[5] / "deployment" / "process_monitor.sh"
LOGINS = {"connectors": "postgresql://pipeshub_connectors_login@db/x", "indexing": "postgresql://pipeshub_indexing_login@db/x",
          "query": "postgresql://pipeshub_query_login@db/x"}


def _worker_login(variable: str) -> str:
    """The service whose login the harness worker's ``variable`` holds, given every service its own login (the Compose layout)."""
    text = SCRIPT.read_text()
    functions = "".join(re.findall(r"^\w+\(\) \{\n.*?^\}\n", text, re.S | re.M))
    hide = re.search(r"^export -n PG_CORE_QUERY_URL .*$", text, re.M)
    start = re.search(r"^\s*\((.*?); PIPESHUB_SERVICE=harness exec python -m app\.harness_main\) &$", text, re.M)
    assert hide and start, "the export -n line or the harness worker's start line not found in process_monitor.sh"
    shell_env = {"PATH": "/usr/bin:/bin", **{f"PG_CORE_{s.upper()}_URL": url for s, url in LOGINS.items()}}
    out = subprocess.run(["bash", "-c", f'{functions}\n{hide.group(0)}\n({start.group(1)}; printf "%s" "${variable}")'],
                         env=shell_env, capture_output=True, text=True, check=True).stdout
    [svc] = [s for s, url in LOGINS.items() if url == out]
    return svc


async def test_the_harness_workers_login_writes_and_searches_memory_on_pgvector(env) -> None:  # noqa: F811
    from app.services.vector_db.pgvector.config import PgVectorConfig
    from app.services.vector_db.pgvector.pgvector import PgVectorService

    port = env.start_bouncer()
    login = _worker_login("PGVECTOR_DSN")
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


@asynccontextmanager
async def _worker_stores(env):  # noqa: ANN001, ANN202, F811
    """The worker's two stores on its own two logins: its settings in PostgreSQL (key access enforced) and its vectors."""
    from app.config.configuration_service import ConfigurationService
    from app.config.providers.postgres_store import PostgresKeyValueStore
    from app.core.db import DbConfig
    from app.services.pg_runtime import RuntimeDb
    from app.services.vector_db.pgvector.config import PgVectorConfig
    from app.services.vector_db.pgvector.pgvector import PgVectorService

    port = env.start_bouncer()
    settings = _worker_login("PG_CORE_URL")
    runtime = RuntimeDb(DbConfig(service=settings, dsn=env.dsn(settings, port)))
    with patch.object(ConfigurationService, "_start_watch"):
        config = ConfigurationService(logger, PostgresKeyValueStore(lambda v: json.dumps(v).encode(), json.loads, runtime=runtime))
    svc = await PgVectorService.create(PgVectorConfig(
        dsn=env.dsn(_worker_login("PGVECTOR_DSN"), port), jobs_dsn=env.dsn("jobs", port), pool_max=4, placement="none"))
    admin = await env.admin()
    try:
        assert await admin.fetchval("SELECT enforce FROM platform.kv_access") is True
        yield svc, config, admin
    finally:
        await admin.close()
        await svc.disconnect()
        await (await runtime.db()).close()


async def test_the_harness_workers_logins_build_the_memory_index_with_the_settings_in_postgresql(env) -> None:  # noqa: F811
    """The whole job: its keys (manifest, epochs, watermarks) through PG_CORE_URL's login, its points through PGVECTOR_DSN's,
    in the collection's real name, which is the same under every collection strategy."""
    from app.services.vector_db.collection_manifest import MANIFEST_ENTRY_PREFIX
    from app.services.vector_db.strategies.per_connector_type import (
        PerConnectorTypeStrategy,
    )
    from app.services.vector_db.strategies.single import SingleCollectionStrategy

    async with _worker_stores(env) as (svc, config, admin):
        async def entries() -> dict[str, dict]:
            rows = await admin.fetch("SELECT key, value FROM platform.kv_entries WHERE starts_with(key, $1)", MANIFEST_ENTRY_PREFIX)
            return {row["key"].removeprefix(MANIFEST_ENTRY_PREFIX): json.loads(row["value"]) for row in rows}

        world = World(svc, "pgvector", config=config, strategy=SingleCollectionStrategy())
        world.authority.put(world.org, world.item(PERSON, 1))
        assert (await world.run(world.projector().catch_up(world.org, PERSON))).complete
        assert await world.held(PERSON) == {"item-1": "v1"}
        assert {name: e["strategy_name"] for name, e in (await entries()).items()} == {"memory": "single"}
        # the next job, in a process that knows nothing of the first and runs another strategy: it changes the same entry
        world.authority.put(world.org, world.item(PERSON, 2))
        again = World(svc, "pgvector", config=config, strategy=PerConnectorTypeStrategy())
        again.org, again.authority = world.org, world.authority
        assert (await again.run(again.projector().catch_up(world.org, PERSON))).complete
        assert await again.held(PERSON) == {"item-1": "v1", "item-2": "v1"}
        assert {name: e["strategy_name"] for name, e in (await entries()).items()} == {"memory": PerConnectorTypeStrategy().strategy_name()}


async def test_a_round_indexes_what_a_job_could_not_before_the_worker_might_record_the_collection(env) -> None:  # noqa: F811
    """A job refused before platform_0033 is not sent again: the worker's next round finds its partition without a watermark."""
    from app.services.vector_db.strategies.single import SingleCollectionStrategy

    versions = pathlib.Path(__file__).resolve().parents[4] / "db" / "versions" / "platform"
    env.cluster.psql(env.db, file=versions / "0032_kv_memory_reset.sql")
    async with _worker_stores(env) as (svc, config, _):
        async def answer(world: World):  # noqa: ANN202
            with for_org(world.org, job="test"):
                await svc.make_searchable(world.index.collection)
                return await MemorySearch(world.index, world.embedder, logger, world.sparse).search(  # type: ignore[arg-type]
                    world.org, PERSON, "line 1", authority_seq=world.authority.head(world.org, PERSON))

        before = World(svc, "pgvector", config=config, strategy=SingleCollectionStrategy())
        before.authority.put(before.org, before.item(PERSON, 1))
        with pytest.raises(Exception, match="row-level security"):
            await before.run(before.projector().catch_up(before.org, PERSON))
        assert (await answer(before)).outcome is SearchOutcome.INCOMPLETE     # not searched in full, never "nothing found"

        env.cluster.psql(env.db, file=versions / "0033_kv_memory_manifest.sql")
        after = World(svc, "pgvector", config=config, strategy=SingleCollectionStrategy())      # the worker started again
        after.org, after.authority = before.org, before.authority
        await after.projector().tick([after.org])
        found = await answer(after)
        assert found.outcome is SearchOutcome.RESULTS and found.reasons == ()
        assert {part.hit.part_id for part in found.items} == {"item-1"}
