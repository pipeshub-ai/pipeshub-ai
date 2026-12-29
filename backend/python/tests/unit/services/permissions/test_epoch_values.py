"""Reading the permission epochs: what a moved counter reads as on each store, 0 for one never moved, and "unknown"
(None) whenever anything cannot be read, so no epoch-keyed cache is served from a value nobody checked."""
from __future__ import annotations

import fakeredis
import pytest

from app.services.permissions.epochs import (
    PgEpochCounters,
    RedisEpochCounters,
    connector_epoch_key,
    principal_epoch_key,
    read_values,
)
from app.services.pg_state import PgState

KEYS = [connector_epoch_key("org1", "conn1"), principal_epoch_key("org1", "user1")]


async def test_redis_reads_what_a_bump_wrote_under_the_namespace() -> None:
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    counters = RedisEpochCounters(lambda: r, namespace="ns")
    assert await counters.values(KEYS) == [0, 0]
    await counters.bump(KEYS[:1])
    moved, never = await counters.values(KEYS)
    assert moved > 10**15 and never == 0
    await counters.bump(KEYS[:1])
    assert (await counters.values(KEYS))[0] == moved + 1


async def test_redis_junk_reads_as_unknown() -> None:
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    await r.set("ns:" + KEYS[0], "not-a-number")
    assert await RedisEpochCounters(lambda: r, namespace="ns").values(KEYS) is None


class _Uow:
    """platform.kv_entries as the two statements the counters use see it."""

    def __init__(self, rows: dict[str, str]) -> None:
        self.rows = rows

    async def __aenter__(self):  # noqa: ANN204
        return self

    async def __aexit__(self, *exc) -> None: ...

    async def fetchval(self, sql: str, key: str, base: int) -> int:
        assert "pipeshub:state.incrfrom" in sql
        self.rows[key] = str(int(self.rows.get(key, base)) + 1)
        return int(self.rows[key])

    async def fetch(self, sql: str, keys: list[str]) -> list[dict]:
        assert "pipeshub:state.values" in sql
        return [{"key": k, "v": self.rows[k]} for k in keys if k in self.rows]


class _Runtime:
    def __init__(self) -> None:
        self.rows: dict[str, str] = {}

    async def db(self):  # noqa: ANN202
        return self

    def runtime_uow(self, *, write: bool) -> _Uow:
        return _Uow(self.rows)


async def test_postgres_reads_the_whole_key_a_bump_wrote() -> None:
    rt = _Runtime()
    counters = PgEpochCounters(PgState(rt))  # type: ignore[arg-type]
    assert await counters.values(KEYS) == [0, 0]
    await counters.bump(KEYS[:1])
    assert list(rt.rows) == [KEYS[0]]  # stored under the key itself, no prefix
    moved, never = await counters.values(KEYS)
    assert moved > 10**15 and never == 0
    rt.rows[KEYS[1]] = "junk"
    assert await counters.values(KEYS) is None


async def test_a_failed_or_short_read_is_unknown() -> None:
    class Down:
        async def values(self, keys):  # noqa: ANN202
            raise ConnectionError("store down")

    class Short:
        async def values(self, keys):  # noqa: ANN202
            return [1]

    assert await read_values(Down(), KEYS) is None  # type: ignore[arg-type]
    assert await read_values(Short(), KEYS) is None  # type: ignore[arg-type]


@pytest.mark.parametrize("keys", [[], KEYS])
async def test_nothing_to_read_or_all_read(keys) -> None:
    class Fine:
        async def values(self, k):  # noqa: ANN202
            return [7] * len(k)

    assert await read_values(Fine(), keys) == [7] * len(keys)  # type: ignore[arg-type]


async def test_redis_cluster_reads_keys_of_different_slots() -> None:
    """A cluster client refuses MGET across slots (CROSSSLOT); the read must not depend on it."""
    class Cluster(fakeredis.aioredis.FakeRedis):
        async def mget(self, *a, **k):  # noqa: ANN202
            raise RuntimeError("CROSSSLOT Keys in request don't hash to the same slot")
    r = Cluster(decode_responses=True)
    counters = RedisEpochCounters(lambda: r, namespace="ns")
    await counters.bump(KEYS[:1])
    moved, never = await counters.values(KEYS)
    assert moved > 10**15 and never == 0
