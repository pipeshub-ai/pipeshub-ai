"""Run one query on a connector that limits tables, with what it reads checked in the query's own transaction.

The table check (``app.utils.sql_table_guard``) decides from the query's text which tables it reads. This module makes
the database run exactly that: before the query, in the same read-only transaction on the same connection, each table
the text names is locked and then looked at in the catalog, so what the query reads is what was checked, and nothing
can replace it between the two.

PostgreSQL: the search path is ``pg_catalog`` only for the transaction (a name the text leaves without a schema
resolves nowhere else); each relation gets ``LOCK TABLE ... IN ACCESS SHARE MODE`` (it runs no code of the relation,
and it keeps the relation from being dropped or replaced until the transaction ends); then ``pg_class`` is read: every
relation and every inheritance child or partition below it must be a plain or partitioned table with no row-level
security, and every live column of it must have a type in ``pg_catalog``. Anything else is refused with a fixed text.

MariaDB: in a read-only transaction each table is touched by ``SELECT 1 FROM t WHERE 0`` (it takes the table's
metadata lock, held until the transaction ends, and reads no row, view definition or function), then
``information_schema`` must show a base table of a plain engine for each.

What stops working on such a connector, on purpose: views, materialised views, foreign tables, tables with row-level
security, tables with a column of a type that is not built in (enum, domain, composite and extension types), tables of
engines that read elsewhere. Their rows are not read by a query whose people are limited.

The connection comes from the clients' own pool; nothing here changes how a connector syncs.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.utils.sql_call_check import (
    MARIADB_RELATION_CHECK,
    MARIADB_TABLE_ENGINES,
    POSTGRES_CAST_CHECK,
    POSTGRES_RELATION_CHECK,
    POSTGRES_SEARCH_PATH,
)

Relation = tuple["str | None", str]


class RelationsRefused(Exception):
    """A relation the query reads is not one that may be read here; the query was not run."""


class TablesUnqualified(Exception):
    """A table of the query is written without its schema, and the search path holds no schema to find it in."""


class CallsRefused(Exception):
    """The database holds a function that a cast could run outside ``pg_catalog``; the query was not run."""


def _pg_quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _my_quote(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def _client_timeout(timeout_s: float | None) -> float | None:
    return timeout_s + 10.0 if timeout_s else None


async def run_limited_postgres(
    client: Any,  # noqa: ANN401
    query: str,
    relations: Sequence[Relation],
    *,
    timeout_s: int,
    max_rows: int | None = None,
) -> tuple[list[str], list[tuple[Any, ...]]]:
    """Run ``query`` (every table of it written with its schema) in a read-only transaction, after the checks in the
    module doc. ``relations`` are the ``(schema, name)`` pairs of the tables ``query`` reads, as the server spells them.
    Raises ``RelationsRefused`` or ``CallsRefused`` before the query runs, or the server's own error."""
    if any(schema is None for schema, _ in relations):
        raise TablesUnqualified
    if not client.is_connected():
        await client.connect()
    pool = client.get_pool()
    if pool is None:
        raise RuntimeError("PostgreSQL pool not initialized")
    wanted = sorted({(str(schema), name) for schema, name in relations})
    async with pool.acquire(timeout=client.pool_acquire_timeout) as conn:
        async with conn.transaction(readonly=True):
            await conn.execute(f"SET LOCAL statement_timeout = {int(timeout_s) * 1000}")
            # For this transaction only: the setting ends with it.
            await conn.execute("SELECT pg_catalog.set_config('search_path', $1, true)", POSTGRES_SEARCH_PATH)
            for schema, name in wanted:
                try:
                    await conn.execute(f"LOCK TABLE {_pg_quote(schema)}.{_pg_quote(name)} IN ACCESS SHARE MODE")
                except Exception as exc:
                    if getattr(exc, "sqlstate", None) == "42809":  # wrong_object_type: it cannot be locked, so it is no table
                        raise RelationsRefused from None
                    raise
            refuse = await conn.fetchval(
                POSTGRES_RELATION_CHECK, [s for s, _ in wanted], [n for _, n in wanted],
            )
            if refuse is not False:
                raise RelationsRefused
            # Defence in depth: a cast from or to a built-in type that runs a function of another schema.
            if await conn.fetchval(POSTGRES_CAST_CHECK) is not False:
                raise CallsRefused
            client_timeout = _client_timeout(timeout_s)
            statement = await conn.prepare(query, timeout=client_timeout)
            attributes = statement.get_attributes()
            if not attributes:
                raise ValueError("Only statements that return rows can be run here.")
            if max_rows is None:
                rows = await statement.fetch(timeout=client_timeout)
            else:
                cursor = await statement.cursor(timeout=client_timeout)
                rows = await cursor.fetch(max_rows, timeout=client_timeout)
            return [a.name for a in attributes], [tuple(r) for r in rows]


async def run_limited_mariadb(
    client: Any,  # noqa: ANN401
    query: str,
    relations: Sequence[Relation],
    *,
    timeout_s: int,
    max_rows: int | None = None,
) -> tuple[list[str], list[Any]]:
    """Run ``query`` in a read-only transaction after the checks in the module doc. A table written with no schema is
    one of the connection's own database. Raises ``RelationsRefused`` before the query runs, or the server's error."""
    if not client.is_connected():
        await client.connect()
    pool = client._pool  # noqa: SLF001 - the one connection the checks and the query must share
    if pool is None:
        raise RuntimeError("MariaDB pool not initialized")
    wanted = sorted({(schema, name) for schema, name in relations}, key=lambda r: (r[0] or "", r[1]))
    async with pool.connection() as conn:
        cursor = None
        try:
            cursor = conn.cursor(buffered=True)
            await cursor.execute("START TRANSACTION READ ONLY")
            current = None
            if any(schema is None for schema, _ in wanted):
                await cursor.execute("SELECT DATABASE()")
                row = await cursor.fetchone()
                current = row[0] if row else None
                if not current:
                    raise RelationsRefused
            for schema, name in wanted:
                qualified = f"{_my_quote(schema)}." if schema else ""
                await cursor.execute(f"SELECT 1 FROM {qualified}{_my_quote(name)} WHERE 0")
                await cursor.fetchall()
            for schema, name in wanted:
                await cursor.execute(MARIADB_RELATION_CHECK, (schema or current, name))
                rows = await cursor.fetchall()
                if not any(
                    r[0] == (schema or current) and r[1] == name and r[2] == "BASE TABLE"
                    and str(r[3] or "").lower() in MARIADB_TABLE_ENGINES
                    for r in rows
                ):
                    raise RelationsRefused
            statement = f"SET STATEMENT max_statement_time={int(timeout_s)} FOR {query}"
            await cursor.close()
            cursor = conn.cursor(buffered=not max_rows)
            async with client._deadline(conn.connection_id, timeout_s):  # noqa: SLF001
                await cursor.execute(statement)
                if not cursor.description:
                    raise ValueError("Only statements that return rows can be run here.")
                columns = [d[0] for d in cursor.description]
                rows = await (cursor.fetchmany(max_rows) if max_rows else cursor.fetchall())
                await cursor.close()
            return columns, rows
        finally:
            try:
                await conn.rollback()
            except Exception:  # noqa: BLE001 - the connection is returned to the pool either way
                pass
            if cursor is not None:
                try:
                    await cursor.close()
                except Exception:  # noqa: BLE001
                    pass
