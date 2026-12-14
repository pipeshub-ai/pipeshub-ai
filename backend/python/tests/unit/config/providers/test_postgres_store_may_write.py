"""``PostgresKeyValueStore.may_write``: the rolled-back write it asks with carries the value the real write would (the stored
one when none is given, empty when nothing is stored), so a rule on the value answers as it would for that write."""

from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest

from app.config.providers.postgres_store import PostgresKeyValueStore

KEY = "/services/x"


class _Runtime:
    """One table in memory: each unit works on a copy that is kept only when the unit ends without an exception."""

    def __init__(self, rows: dict[str, bytes] | None = None) -> None:
        self.rows = dict(rows or {})
        self.written: list[bytes] = []   # the value of each kv.set statement
        self.ends: list[str] = []        # "commit" or "rollback" per unit
        self.cfg = SimpleNamespace()

    async def db(self):  # noqa: ANN202
        rt = self

        class _Tx:
            def __init__(self, rows: dict[str, bytes]) -> None:
                self.rows = rows

            async def fetchval(self, sql: str, key: str, *args):  # noqa: ANN202
                if "kv.get" in sql:
                    return self.rows.get(key)
                assert "kv.set" in sql
                rt.written.append(args[0])
                self.rows[key] = args[0]
                return True

        class _Db:
            @contextlib.asynccontextmanager
            async def runtime_uow(self, write: bool = False, org: bool = False):  # noqa: ANN202
                tx = _Tx(dict(rt.rows))
                try:
                    yield tx
                except BaseException:
                    rt.ends.append("rollback")
                    raise
                rt.rows = tx.rows
                rt.ends.append("commit")

        return _Db()


def _store(rt: _Runtime) -> PostgresKeyValueStore:
    store = PostgresKeyValueStore(bytes, bytes, runtime=rt)
    store._last_purge = float("inf")  # no housekeeping unit
    return store


@pytest.mark.parametrize(("stored", "value", "written"), [
    ({}, b"enc-value", b"enc-value"),                # the value given is what the check writes
    ({KEY: b"old"}, b"", b""),                       # an empty value given stays empty
    ({KEY: b"old"}, None, b"old"),                   # no value: the stored one is written back
    ({}, None, b""),                                 # no value and nothing stored: empty
])
async def test_the_check_writes_the_value_the_write_would_and_keeps_nothing(stored, value, written) -> None:
    rt = _Runtime(stored)
    store = _store(rt)
    assert await (store.may_write(KEY) if value is None else store.may_write(KEY, value))
    assert rt.written == [written]
    assert rt.ends == ["rollback"]
    assert rt.rows == stored  # nothing persists
