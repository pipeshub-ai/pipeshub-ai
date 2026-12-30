"""Compare-and-set on the PostgreSQL store against a real, migrated database.

The keys are under a prefix the connectors role may write, so the suite also passes on a database migrated with
``PG_KV_ACCESS=enforce`` (pg-runtime.yml runs it on both)."""

import json

import pytest

from app.config.providers.postgres_store import PostgresKeyValueStore
from tests.integration.kv.cas_cases import (
    check_a_guarded_write_needs_the_guard_in_the_same_operation,
    check_conflict_is_false_and_value_is_kept,
    check_exactly_one_concurrent_writer_wins,
)

_P = "/services/connectors/cas-it-"


def make(runtime) -> PostgresKeyValueStore:
    return PostgresKeyValueStore(lambda v: json.dumps(v).encode(), json.loads, runtime=runtime)


async def test_conflict_is_false_and_nothing_is_written(runtime, uid) -> None:
    await check_conflict_is_false_and_value_is_kept(make(runtime), f"{_P}{uid}/a")


async def test_a_guarded_write_needs_the_guard_in_the_same_operation(runtime, uid) -> None:
    await check_a_guarded_write_needs_the_guard_in_the_same_operation(make(runtime), f"{_P}{uid}/g", f"{_P}{uid}/fence")


async def test_exactly_one_concurrent_writer_wins(runtime, uid) -> None:
    await check_exactly_one_concurrent_writer_wins(make(runtime), f"{_P}{uid}/b")


async def test_a_backend_failure_raises_instead_of_reporting_a_conflict(runtime, uid, monkeypatch) -> None:
    from app.services.pg_runtime import RuntimeDb

    monkeypatch.setenv("PG_CORE_URL", "postgresql://nobody@127.0.0.1:1/none")
    broken = make(RuntimeDb())
    with pytest.raises(ConnectionError):
        await broken.compare_and_set(f"{_P}{uid}/c", None, {"n": 1})


async def test_a_swap_keeps_the_keys_expiry(runtime, uid) -> None:
    store, key = make(runtime), f"{_P}{uid}/ttl"
    assert await store.create_key(key, {"n": 1}, ttl=120) is True
    assert await store.compare_and_set(key, await store.get_raw(key), {"n": 2}) is True
    db = await runtime.db()
    async with db.runtime_uow() as tx:
        expires = await tx.fetchval("/* pipeshub:test.ttl */ SELECT expires_at FROM platform.kv_entries WHERE key = $1", key)
    assert expires is not None
