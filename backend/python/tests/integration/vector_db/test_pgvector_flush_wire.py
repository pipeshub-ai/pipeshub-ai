"""The pgvector wire take against the bytes asyncpg sends for the two real write statements, with its statement cache off.

``PgVectorService.wire_costs()`` charges ``per_flush`` for the statement's text, which the client sends in a Parse (two Parse messages)
on every call when its statement cache is off, as behind a pooler. Here the real ``_INSERT_NEW`` and ``_UPDATE_OLD`` run on a migrated
database through a byte-counting TCP proxy with ``statement_cache_size=0``; the size function the unit bound test uses must match
what the client sent, and the take must cover it for one-point flushes and larger ones.

Needs PostgreSQL with pgvector, migrated. Either the kernel fixtures (``KERNEL_TEST_PG_BINS`` and ``KERNEL_TEST_PGBOUNCER``, as the
pgvector provider workflow sets them) or one server started by hand: ``PGVECTOR_WIRE_ADMIN_URL=postgresql://postgres@127.0.0.1:<port>/postgres``
(trust auth; a pgvector PostgreSQL 17 container) with ``KERNEL_TEST_MIGRATE_PYTHON`` set to an interpreter that has ``backend/db``'s
requirements.
"""

from __future__ import annotations

import asyncio
import os
import random
import secrets
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING

import asyncpg
import pytest

from app.modules.transformers import vector_budget as vb
from app.services.vector_db.pgvector import writes
from app.services.vector_db.pgvector.config import PgVectorConfig
from app.services.vector_db.pgvector.pgvector import PgVectorService
from tests.integration.db.conftest import Env, _py, cluster, env  # noqa: F401  (fixtures)
from tests.support import wire_points as wp
from tests.support import wire_serialisers as ws

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
ORG = "a" * 24
DIMS = 128


def _server_target() -> Iterator[SimpleNamespace]:
    """A migrated database on the server named by ``PGVECTOR_WIRE_ADMIN_URL``."""
    admin_url = os.environ.get("PGVECTOR_WIRE_ADMIN_URL")
    if not admin_url:
        pytest.skip("set KERNEL_TEST_PG_BINS and KERNEL_TEST_PGBOUNCER, or PGVECTOR_WIRE_ADMIN_URL")
    base, _, _ = admin_url.rpartition("/")
    port = int(base.rsplit(":", 1)[1])
    db = f"pgwire_{uuid.uuid4().hex[:10]}"

    async def run(sql: str) -> None:
        c = await asyncpg.connect(admin_url)
        try:
            await c.execute(sql)
        finally:
            await c.close()

    asyncio.run(run(f"CREATE DATABASE {db}"))
    _py("db.bootstrap_roles", {"PG_ADMIN_URL": f"{base}/{db}", "PG_BOOTSTRAP_EXTENSIONS": "vector,pg_trgm", "PG_BOOTSTRAP_ALLOW_NO_PASSWORD": "1"})
    _py("db.migrate", {"PG_MIGRATE_URL": f"postgresql+psycopg://pipeshub_migrate@127.0.0.1:{port}/{db}"})

    async def admin() -> asyncpg.Connection:
        return await asyncpg.connect(f"postgresql://postgres@127.0.0.1:{port}/{db}")

    def dsn(svc: str, p: int) -> str:
        return f"postgresql://pipeshub_{svc}{'' if svc == 'jobs' else '_login'}@127.0.0.1:{p}/{db}"

    yield SimpleNamespace(port=port, db=db, dsn=dsn, admin=admin)
    asyncio.run(run(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)"))


if os.environ.get("KERNEL_TEST_PG_BINS") and os.environ.get("KERNEL_TEST_PGBOUNCER"):
    # The kernel fixtures (the pgvector provider workflow): a migrated database of the ``cluster`` server. No pooler is in the
    # measured path; ``env`` needs the pooler binary for its other users.

    @pytest.fixture
    def target(env: Env) -> SimpleNamespace:
        return SimpleNamespace(port=env.cluster.port, db=env.db, dsn=env.dsn, admin=env.admin)

else:

    @pytest.fixture
    def target() -> Iterator[SimpleNamespace]:
        yield from _server_target()


async def test_the_take_covers_what_asyncpg_sends_for_both_statements_with_the_cache_off(target) -> None:
    sent = 0

    async def pipe(r: asyncio.StreamReader, w: asyncio.StreamWriter, count: bool) -> None:
        nonlocal sent
        try:
            while data := await r.read(65536):
                if count:
                    sent += len(data)
                w.write(data)
                await w.drain()
        except OSError:
            pass
        finally:
            w.close()

    async def handle(cr: asyncio.StreamReader, cw: asyncio.StreamWriter) -> None:
        sr, sw = await asyncio.open_connection("127.0.0.1", target.port)
        await asyncio.gather(pipe(cr, sw, True), pipe(sr, cw, False))

    seed = secrets.randbits(32)
    print(f"seed {seed}")
    rng = random.Random(seed)
    svc = await PgVectorService.create(
        PgVectorConfig(dsn=target.dsn("indexing", target.port), jobs_dsn=target.dsn("jobs", target.port), pool_max=2, placement="none")
    )
    try:
        await svc.upsert_points("records", wp.make_points(rng, 1, DIMS, org=ORG, nnz=2))  # defines the collection and the org's space
        admin = await target.admin()
        try:
            coll = (await admin.fetch("SELECT collection_id FROM retrieval.collections WHERE name = 'records'"))[0][0]
            space = (await admin.fetch("SELECT space_id FROM retrieval.org_spaces WHERE org_id = $1", ORG))[0][0]
        finally:
            await admin.close()
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        proxy_port = server.sockets[0].getsockname()[1]
        conn = await asyncpg.connect(host="127.0.0.1", port=proxy_port, user="postgres", database=target.db, statement_cache_size=0)
        costs = object.__new__(PgVectorService).wire_costs()
        assert costs.per_flush == 736 + 2 * max(len(writes._INSERT_NEW.encode()), len(writes._UPDATE_OLD.encode()))
        try:
            # The first call with a custom type (vector) makes asyncpg introspect it once; that is not the statement's own bytes.
            warm = writes.prepare(wp.make_points(rng, 1, DIMS, org=ORG, nnz=1))
            wtx = conn.transaction()
            await wtx.start()
            await conn.fetch(writes._INSERT_NEW, warm.org, coll, space, warm.point_ids, warm.group_keys, warm.vrids, warm.block_ids,
                             warm.ent_types, warm.ent_ids, warm.ent_kinds, warm.ent_levels, warm.embeddings, warm.term_start,
                             warm.term_end, warm.terms, warm.weights, warm.payloads, warm.contents, warm.owner_ids, warm.item_ids,
                             warm.partition_keys, warm.statuses, list(warm.point_ids), warm.said_ats)
            await wtx.rollback()
            for n, nnz, membership in ((1, 0, "none"), (1, 2, "small"), (1, 200, "scope"), (2, 30, "small"), (20, 200, "small"), (50, 150, "small")):
                points = wp.make_points(rng, n, DIMS, org=ORG, nnz=nnz, membership=membership)
                b = writes.prepare(points)
                args = (b.org, coll, space, b.point_ids, b.group_keys, b.vrids, b.block_ids, b.ent_types, b.ent_ids, b.ent_kinds,
                        b.ent_levels, b.embeddings, b.term_start, b.term_end, b.terms, b.weights, b.payloads, b.contents,
                        b.owner_ids, b.item_ids, b.partition_keys, b.statuses)
                todo = list(b.point_ids)
                take = vb.wire_take(object.__new__(PgVectorService), DIMS, points)
                model_args = ws.pg_bind_bytes(points, groups=False)
                tx = conn.transaction()
                await tx.start()
                try:
                    for name, sql in (("insert", writes._INSERT_NEW), ("update", writes._UPDATE_OLD)):
                        if name == "update":
                            await conn.fetch(writes._LOCK_OLD, b.org, coll, space, todo)
                        before = sent
                        await conn.fetch(sql, *args, todo, b.said_ats)
                        await asyncio.sleep(0.05)
                        got = sent - before
                        model = model_args + ws.BIND_FRAMING + ws.parse_bytes(sql)
                        cell = f"{name} n={n} nnz={nnz} {membership}: asyncpg sent {got} B, the size function {model} B, the take {take} B"
                        assert abs(got - model) <= 64 + 0.002 * got, cell
                        assert got <= take, cell
                finally:
                    await tx.rollback()
        finally:
            await conn.close()
            server.close()
    finally:
        await svc.disconnect()
