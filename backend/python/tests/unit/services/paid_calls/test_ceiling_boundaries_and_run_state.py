"""Ceiling boundary (6 x N), counters under concurrency, row-key shapes, error-contract shapes."""

from __future__ import annotations

import asyncio

import fakeredis
import pytest

from app.services.paid_calls.ceilings import (
    RedisCounters,
    SpendCeilings,
    table_rows_ceiling,
)
from app.services.paid_calls.endpoint import API_PREFIX
from app.services.paid_calls.interface import (
    PaidCallRefused,
    PaidCallsLeaves,
    PaidCeilingExceeded,
    TablePurpose,
)
from app.utils.concurrency import max_table_rows_for_llm
from tests.unit.services.paid_calls.table_support import (
    Provider,
    install_provider,
    open_remote,
    paid_cache,
)
from tests.unit.services.paid_calls.test_table_remote_equivalence import variables


def _redis_ceilings() -> SpendCeilings:
    redis = fakeredis.FakeAsyncRedis()
    return SpendCeilings(RedisCounters(lambda: redis, lambda k: f"qa:{k}"), max_pages=lambda: 500)


async def test_default_row_ceiling_is_six_times_the_row_budget_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PAID_CALLS_TABLE_ROWS_PER_RECORD", raising=False)
    n = max_table_rows_for_llm()
    assert table_rows_ceiling() == 6 * n
    spend = _redis_ceilings()
    await spend.charge_table("j", TablePurpose.TABLE_ROWS, rows=6 * n)          # exactly 6N: allowed
    with pytest.raises(PaidCeilingExceeded) as over:
        await spend.charge_table("j", TablePurpose.TABLE_ROWS, rows=1)          # 6N + 1: refused
    assert over.value.scope == "table_rows"


async def test_row_ceiling_follows_the_row_budget_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PAID_CALLS_TABLE_ROWS_PER_RECORD", raising=False)
    monkeypatch.setenv("MAX_TABLE_ROWS_FOR_LLM", "250")
    assert table_rows_ceiling() == 6 * max_table_rows_for_llm()


async def test_concurrent_charges_never_pass_the_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAID_CALLS_TABLE_ROWS_PER_RECORD", "100")
    monkeypatch.setenv("PAID_CALLS_TABLE_CALLS_PER_RECORD", "50")
    spend = _redis_ceilings()

    async def one(purpose: TablePurpose) -> bool:
        try:
            await spend.charge_table("jc", purpose, rows=1)
        except PaidCeilingExceeded:
            return False
        return True

    rows = await asyncio.gather(*(one(TablePurpose.TABLE_ROWS) for _ in range(400)))
    calls = await asyncio.gather(*(one(TablePurpose.CSV_SUMMARY) for _ in range(400)))
    assert sum(rows) == 100 and sum(calls) == 50


def _keyed(purpose: TablePurpose) -> dict:
    return dict(variables()[purpose])


BAD_KEYS = {
    "int keys": lambda v: {**v, "keys": list(range(len(v["keys"])))},
    "lowercase": lambda v: {**v, "keys": [k.lower() for k in v["keys"]]},
    "duplicate": lambda v: {**v, "keys": [v["keys"][0]] * len(v["keys"])},
    "count mismatch": lambda v: {**v, "row_count": len(v["keys"]) + 1},
    "row_count str": lambda v: {**v, "row_count": str(len(v["keys"]))},
    "row_count bool": lambda v: {**v, "row_count": True},
    "five chars": lambda v: {**v, "keys": [k + "A" for k in v["keys"]]},
    "nul in key": lambda v: {**v, "keys": ["AA\x00A", *v["keys"][1:]]},
}


@pytest.mark.parametrize("purpose", [TablePurpose.TABLE_ROWS, TablePurpose.TABLE_FIRST])
@pytest.mark.parametrize("label", list(BAD_KEYS))
async def test_malformed_row_keys_are_refused_and_free(monkeypatch: pytest.MonkeyPatch, purpose: TablePurpose, label: str) -> None:
    provider = install_provider(monkeypatch, Provider())
    remote = await open_remote()
    good = _keyed(purpose)
    if len(good["keys"]) < 2 and label == "duplicate":
        pytest.skip("one key")
    with paid_cache(monkeypatch), remote.record():
        response = await remote.paid._send(
            f"{API_PREFIX}/table/call", run=remote.run, deadline_s=5.0,
            json={"purpose": purpose.value, "variables": BAD_KEYS[label](good)},
        )
    assert response.status_code == 403, (label, response.status_code, response.text)
    assert provider.total == 0


async def test_a_run_whose_state_is_gone_leaves_the_calling_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """Core refuses a foreign or unknown run -> ``PaidCallRefused`` (leaves). Redis lost the run (failover, flush,
    TTL): the endpoint answers 410 ``run_not_found``. The pod must not treat it as an ordinary model failure."""
    install_provider(monkeypatch, Provider())
    remote = await open_remote()
    await remote.world.redis.flushall()
    with paid_cache(monkeypatch), remote.record():
        with pytest.raises(PaidCallsLeaves):
            try:
                await remote.paid.table_purpose(remote.run, TablePurpose.TABLE_ROWS, _keyed(TablePurpose.TABLE_ROWS))
            except Exception as exc:
                if isinstance(exc, PaidCallsLeaves):
                    raise
                pytest.fail(f"run_not_found arrived as {type(exc).__name__}: {exc}")


async def test_a_ninth_ocr_call_on_one_page_is_refused_and_eight_pass() -> None:
    spend = _redis_ceilings()
    for _ in range(8):
        await spend.charge_ocr_page("jo", 3)
    with pytest.raises(PaidCeilingExceeded) as over:
        await spend.charge_ocr_page("jo", 3)
    assert over.value.scope == "ocr_page_calls"
    await spend.charge_ocr_page("jo", 4)


def test_refused_is_a_leaving_class() -> None:
    assert issubclass(PaidCallRefused, PaidCallsLeaves)


class _ExpireFailsOnce:
    """fakeredis whose first ``EXPIRE`` command fails, as a dropped connection between two commands would."""

    def __init__(self, redis: fakeredis.FakeAsyncRedis) -> None:
        self._redis = redis
        self._failed = False

    async def expire(self, *args: object, **kwargs: object) -> object:
        if not self._failed:
            self._failed = True
            raise ConnectionError("dropped")
        return await self._redis.expire(*args, **kwargs)

    def __getattr__(self, name: str) -> object:
        return getattr(self._redis, name)


@pytest.mark.parametrize("op", ["incr_by", "add_member"])
async def test_a_counter_always_gets_its_expiry_even_after_a_failed_step(op: str) -> None:
    redis = fakeredis.FakeAsyncRedis()
    flaky = _ExpireFailsOnce(redis)
    counters = RedisCounters(lambda: flaky, lambda k: f"qa:{k}")
    for _ in range(2):  # the first try may fail; the retry must leave a counter that expires
        try:
            if op == "incr_by":
                await counters.incr_by("k", 5, 60)
            else:
                await counters.add_member("k", "1", 60)
        except ConnectionError:
            continue
    assert 0 < await redis.ttl("qa:k") <= 60


async def test_a_counter_left_without_an_expiry_gets_one_on_its_next_count() -> None:
    redis = fakeredis.FakeAsyncRedis()
    await redis.set("qa:k", 3)
    await redis.sadd("qa:s", "1")
    counters = RedisCounters(lambda: redis, lambda k: f"qa:{k}")
    assert await counters.incr_by("k", 2, 60) == 5
    assert await counters.add_member("s", "2", 60) == 2
    assert 0 < await redis.ttl("qa:k") <= 60
    assert 0 < await redis.ttl("qa:s") <= 60


async def test_a_counter_keeps_the_expiry_of_its_first_count() -> None:
    redis = fakeredis.FakeAsyncRedis()
    counters = RedisCounters(lambda: redis, lambda k: f"qa:{k}")
    await counters.incr_by("k", 1, 60)
    await redis.expire("qa:k", 10)
    await counters.incr_by("k", 1, 60)
    assert await redis.ttl("qa:k") <= 10
