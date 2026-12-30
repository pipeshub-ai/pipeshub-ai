"""``PgState`` over plain asyncpg on a throwaway PostgreSQL that has only ``platform.kv_entries`` (no migrations, no roles).

For running the rate bucket's PostgreSQL tests on a developer machine without the migration tooling. CI uses the real runtime
(``RuntimeDb`` on a migrated database); ``tests/integration/pg_runtime/test_rate_bucket_pg.py`` picks this one only when
``RATE_BUCKET_PG_RAW_URL`` is set and ``PG_RUNTIME_TEST_URL`` is not.
"""

from __future__ import annotations

from typing import Any

import asyncpg

from app.core.db.errors import LockTimeout

DDL = """
CREATE SCHEMA IF NOT EXISTS platform;
CREATE TABLE IF NOT EXISTS platform.kv_entries (
  key text COLLATE "C" PRIMARY KEY, value bytea NOT NULL, expires_at timestamptz, updated_at timestamptz NOT NULL DEFAULT now());
"""


class _Tx:
    def __init__(self, conn: asyncpg.Connection) -> None:
        self._c = conn

    async def _run(self, name: str, *args: Any) -> Any:  # noqa: ANN401
        try:
            return await getattr(self._c, name)(*args)
        except asyncpg.exceptions.LockNotAvailableError as e:
            raise LockTimeout(str(e)) from e

    async def fetchval(self, sql: str, *args: Any) -> Any:  # noqa: ANN401
        return await self._run("fetchval", sql, *args)

    async def execute(self, sql: str, *args: Any) -> Any:  # noqa: ANN401
        return await self._run("execute", sql, *args)

    async def fetch(self, sql: str, *args: Any) -> Any:  # noqa: ANN401
        return await self._run("fetch", sql, *args)


class _Uow:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def __aenter__(self) -> _Tx:
        self._conn = await self._pool.acquire()
        self._tx = self._conn.transaction()
        await self._tx.start()
        return _Tx(self._conn)

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        try:
            if exc_type is None:
                await self._tx.commit()
            else:
                await self._tx.rollback()
        finally:
            await self._pool.release(self._conn)


class RawRuntime:
    """What ``PgState`` needs of ``RuntimeDb``: ``db()`` and ``runtime_uow``."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    @classmethod
    async def open(cls, dsn: str, *, size: int = 12) -> RawRuntime:
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=size)
        async with pool.acquire() as c:
            await c.execute(DDL)
        return cls(pool)

    async def db(self) -> RawRuntime:
        return self

    def runtime_uow(self, *, write: bool = True, **_: object) -> _Uow:
        return _Uow(self._pool)

    async def close(self) -> None:
        await self._pool.close()
