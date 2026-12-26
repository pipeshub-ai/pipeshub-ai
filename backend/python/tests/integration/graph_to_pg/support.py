"""What the graph copy's real-store tests share, whatever the source store: the PostgreSQL side, the install's org and the command line.

A store's test adds its own rig (``reader()``, and how it makes the source read-only) and its world.
"""
from __future__ import annotations

import json
import logging
import os
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest

from app.core.db import DbConfig, KernelDB
from app.core.org_context import for_org
from app.harness.memory_graph import ChatNode, MemoryGraph, chat_node_key
from app.migrations.graph_to_pg.__main__ import main
from app.migrations.graph_to_pg.checkpoints import CheckpointStore, asyncpg_url
from app.migrations.graph_to_pg.stage import Stores
from app.models.entities import Org
from app.services.graph_db.postgres.provider import PostgresGraphProvider

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from app.migrations.graph_to_pg.ports import SourceGraphReader

LOG = logging.getLogger("graph-to-pg-it")
TEST_JOB = "graph-to-pg-test"


def need(var: str) -> str:
    if not os.environ.get(var):
        pytest.skip(f"{var} is not set")
    return os.environ[var]


def pg_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The PostgreSQL logins the copy uses; a missing one skips (CI fails a skip)."""
    for var in ("PG_CORE_URL", "PG_TEST_MIGRATE_URL", "PG_ADMIN_URL"):
        need(var)
    monkeypatch.setenv("PG_JOBS_URL", need("PG_TEST_JOBS_URL"))


async def identity(*orgs: str) -> None:
    """The identity store's live orgs, as the install's sign-up wrote them (the admin login: the services' logins may not write them)."""
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await con.execute("DELETE FROM identity.orgs")
        for o in orgs:
            await con.execute("""INSERT INTO identity.orgs (org_id, domain, contact_email, account_type, created_at, updated_at)
                VALUES ($1, 'example.com', 'admin@example.com', 'business', now(), now())""", o)
    finally:
        await con.close()


async def end_jobs() -> None:
    con = await asyncpg.connect(asyncpg_url(os.environ["PG_TEST_MIGRATE_URL"]))
    try:
        await con.execute("SELECT platform.job_finish(j.id, 'cancelled') FROM platform.jobs j WHERE j.kind = 'graph_migration' AND j.status = 'running'")
    finally:
        await con.close()


def accept_file(path: Path, entries: list[dict]) -> str:
    path.write_text(json.dumps(entries))
    return str(path)


async def add_external_org(source: Any, org: str) -> str:  # noqa: ANN401
    """An account a connector keeps as an organization (Salesforce): copied as a node, never taken for the install's org or another org."""
    external = Org(name="Acme Corp", is_external=True, parent_org_id=org)
    with for_org(org, job=TEST_JOB):
        await source.batch_upsert_nodes([external.to_arango_org()], "organizations")
    return external.id


async def add_chat_node(source: Any, org: str) -> str:  # noqa: ANN401
    """A chat record's node in memory's own collection, written as the application writes it: graph data the copy carries."""
    with for_org(org, job=TEST_JOB):
        await MemoryGraph(source).put_chat_nodes(org, [ChatNode("chat-1", created_at=1, last_activity_at=2)])
    return chat_node_key(org, "chat-1")


class Rig:
    """One test's source, org and PostgreSQL graph, and the copy's command line over them."""

    def __init__(self, source: Any, org: str) -> None:  # noqa: ANN401
        self.source, self.org = source, org
        self.manifest: Any = None
        self.external = ""

    def reader(self) -> SourceGraphReader:
        raise NotImplementedError

    async def build(self) -> Stores:
        db = KernelDB(DbConfig.from_env("connectors"))
        await db.start()
        return Stores(self.reader(), self.source, PostgresGraphProvider(LOG, db), db, CheckpointStore(os.environ["PG_TEST_MIGRATE_URL"]))

    async def run(self, capsys: pytest.CaptureFixture, *argv: str) -> tuple[int, dict]:
        capsys.readouterr()
        code = await main(list(argv), lambda _l: self.build())
        return code, json.loads(capsys.readouterr().out)

    async def backfill(self) -> None:
        """What the app's start-up migration does to the source: the fields one collection keeps in step with another, filled."""
        with for_org(self.org, job=TEST_JOB):
            while await self.source.backfill_code_path_scope(5000, org_id=self.org):
                pass
            assert not await self.source.code_path_scope_pending(org_id=self.org)

    async def pg(self, fn: Callable[..., Awaitable[object]], *, write: bool = False) -> Any:  # noqa: ANN401
        db = KernelDB(DbConfig.from_env("connectors"))
        await db.start()
        try:
            with for_org(self.org, job=TEST_JOB):
                return await db.run(fn, write=write)
        finally:
            await db.close()

    async def rows(self) -> int:
        return await self.pg(lambda tx: tx.fetchval("SELECT (SELECT count(*) FROM graph.nodes n WHERE n.org_id = $1) "
                                                    "+ (SELECT count(*) FROM graph.edges e WHERE e.org_id = $1)", self.org))

    async def wipe_pg(self) -> None:
        for table in ("graph.edges", "graph.nodes"):
            await self.pg(lambda tx, t=table: tx.execute(f"DELETE FROM {t} WHERE org_id = $1", self.org), write=True)
