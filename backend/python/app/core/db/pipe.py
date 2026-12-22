"""Statement mode for read units (prototype, off unless ``PG_READ_PIPELINE=1``): each statement goes to the server with the unit's
prologue in one pipelined round trip and its own implicit transaction, which the Sync ends. No server connection stays held while
the event loop gets back to the unit between statements.

asyncpg cannot pipeline, so these statements go through psycopg 3 (pipeline mode). Its rows are returned as :class:`Row`, which reads
like ``asyncpg.Record``; json and jsonb come back as text, as asyncpg returns them; server errors are raised as asyncpg's exception for
the same SQLSTATE, so ``KernelDB.map_error`` and callers see what they see today.
"""
from __future__ import annotations

import functools
import os
import re
from typing import TYPE_CHECKING, Any

import asyncpg

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

ENABLED = os.environ.get("PG_READ_PIPELINE", "").strip() == "1"
_PARAM = re.compile(r"\$(\d+)")


@functools.lru_cache(maxsize=8192)
def convert(sql: str) -> tuple[str, tuple[int, ...]]:
    """``$n`` placeholders as psycopg's ``%s`` (in order of use; a repeated ``$n`` repeats its value) and literal ``%`` doubled."""
    order = tuple(int(m) for m in _PARAM.findall(sql))
    return _PARAM.sub("%s", sql.replace("%", "%%")), order


class Row:
    """A result row read like ``asyncpg.Record``: by position, by column name, ``get``, ``keys``/``values``/``items``, iteration over values."""
    __slots__ = ("_k", "_v")

    def __init__(self, keys: dict[str, int], values: Sequence[Any]) -> None:
        self._k, self._v = keys, values

    def __getitem__(self, i: int | str | slice) -> Any:  # noqa: ANN401
        return self._v[self._k[i]] if isinstance(i, str) else self._v[i]

    def get(self, key: str, default: Any = None) -> Any:  # noqa: ANN401
        i = self._k.get(key)
        return default if i is None else self._v[i]

    def keys(self) -> Iterator[str]:
        return iter(self._k)

    def values(self) -> Iterator[Any]:
        return iter(self._v)

    def items(self) -> Iterator[tuple[str, Any]]:
        return zip(self._k, self._v, strict=True)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._v)

    def __len__(self) -> int:
        return len(self._v)

    def __contains__(self, key: object) -> bool:
        return key in self._k

    def __eq__(self, other: object) -> bool:
        return tuple(self._v) == tuple(other) if isinstance(other, (Row, tuple, asyncpg.Record)) else NotImplemented

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return "<Row " + " ".join(f"{k}={v!r}" for k, v in self.items()) + ">"


def _row_factory(cursor: Any) -> Any:  # noqa: ANN401
    keys = {c.name: i for i, c in enumerate(cursor.description or ())}
    return lambda values: Row(keys, values)


async def _configure(con: Any) -> None:  # noqa: ANN401
    from psycopg.types.string import TextLoader
    for t in ("json", "jsonb"):
        con.adapters.register_loader(t, TextLoader)


async def open_pool(dsn: str, *, max_size: int, min_size: int, statement_cache_size: int, application_name: str) -> Any:  # noqa: ANN401
    from psycopg_pool import AsyncConnectionPool

    async def configure(con: Any) -> None:  # noqa: ANN401
        await _configure(con)
        con.prepared_max = max(statement_cache_size, 1)

    pool = AsyncConnectionPool(dsn, min_size=max(min(min_size, max_size), 1), max_size=max_size, open=False, configure=configure,
                               kwargs={"autocommit": True, "prepare_threshold": 0, "application_name": application_name})
    await pool.open(wait=False)
    return pool


def _as_asyncpg(e: Exception) -> Exception:
    """A psycopg error as asyncpg's for the same SQLSTATE (``map_error`` and callers read asyncpg types); a lost connection as OSError."""
    state = getattr(e, "sqlstate", None)
    if not state:
        return ConnectionResetError(str(e) or type(e).__name__)
    diag = getattr(e, "diag", None)
    fields = {"C": state, "M": (diag and diag.message_primary) or str(e), "S": (diag and diag.severity) or "ERROR"}
    if diag is not None and diag.message_detail:
        fields["D"] = diag.message_detail
    return asyncpg.PostgresError.new(fields)


class PoolWaitTimeout(Exception):
    """No pooled connection became free in time."""


class RoleLeak(Exception):
    """The prologue found a session-level role on the server connection (the statement itself ran under the unit's role)."""


async def _exec(con: Any, op: str, prologue: str, pro_args: Sequence[Any], sql: str, args: Sequence[Any]) -> Any:  # noqa: ANN401
    """The prologue and the statement in one pipeline, one Sync: one round trip, one implicit transaction."""
    q, order = convert(sql)
    values = [args[k - 1] for k in order]
    async with con.pipeline() as p:
        c1 = con.cursor()
        await c1.execute(prologue, pro_args)
        c2 = con.cursor(row_factory=_row_factory)
        await c2.execute(q, values)
        await p.sync()
        pre = await c1.fetchone()
        rows = await c2.fetchall() if c2.description is not None else None
        status = c2.statusmessage or ""
    if pre is None or pre[0] != "none":
        await con.close()  # never pooled again; the pool drops a closed connection
        raise RoleLeak("a session-level role was left on the pooled connection")
    if op == "fetch":
        return rows or []
    if op == "fetchrow":
        return rows[0] if rows else None
    if op == "fetchval":
        return rows[0][0] if rows else None
    return status


async def run(pool: Any, op: str, prologue: str, pro_args: Sequence[Any], sql: str, args: Sequence[Any], *, timeout_s: float) -> Any:  # noqa: ANN401
    import psycopg
    from psycopg_pool import PoolTimeout
    try:
        async with pool.connection(timeout=timeout_s) as con:
            return await _exec(con, op, prologue, pro_args, sql, args)
    except PoolTimeout as e:
        raise PoolWaitTimeout(str(e)) from e
    except psycopg.Error as e:
        raise _as_asyncpg(e) from e
