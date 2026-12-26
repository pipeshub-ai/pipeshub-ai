"""The query service and the install secret: it reads the secret, never creates it, and a missing secret or store never
stops start-up or a query. Query debits are skipped (and counted) until both are bound, then go out."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest

from app.services.llm_gateway import embed_rate as er
from app.services.llm_gateway import fleet_breaker, query_rate
from app.services.llm_gateway import rate_bucket as rb
from tests.support.embed_rate_state import (
    isolated_embed_rate_state,  # noqa: F401 - fixture
)
from tests.support.eventually import done_without_waiting, until
from tests.support.log_capture import failure_line
from tests.support.rate_bucket_fakes import FakeStore, make_bucket

SECRET = "s" * 64
SKIPPED = "embed_rate_debit_skipped_total{reason=no_secret}"


class _Config:
    """A configuration service whose secret path can fail, be absent, or hold a value. ``create_config_if_absent`` is the
    call that would make a secret: the query service must never reach it."""

    def __init__(self) -> None:
        self.value: Any = None
        self.fail = True
        self.creates = 0
        self.reads: list[dict[str, Any]] = []

    async def get_config(self, path: str, default: Any = None, *, use_cache: bool = True, raise_on_error: bool = False) -> Any:  # noqa: ANN401
        self.reads.append({"path": path, "use_cache": use_cache, "raise_on_error": raise_on_error})
        if self.fail:
            if raise_on_error:
                raise ConnectionError("store down")
            return default
        return self.value if self.value is not None else default

    async def create_config_if_absent(self, *_a: Any, **_k: Any) -> None:  # noqa: ANN401
        self.creates += 1


@pytest.fixture(autouse=True)
def _unbound(isolated_embed_rate_state: None, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811 - a fixture argument
    monkeypatch.setattr(fleet_breaker, "_install_secret", b"unbound-install-secret")
    monkeypatch.setattr(fleet_breaker, "_install_secret_bound", False)
    monkeypatch.setattr(query_rate, "_store_bound", lambda: True)  # the store has its own tests; this is about the secret
    monkeypatch.setattr(rb, "_debit_gate", None)
    rb.METRICS.clear()
    yield
    rb.set_debit_gate(None)


def _adapter(bucket_factory: Any) -> er.EmbeddingRateAdapter:  # noqa: ANN401
    return er.EmbeddingRateAdapter("openAI", {"apiKey": "k"}, "m", object(), registry=rb.LimitsRegistry(), bucket_factory=bucket_factory)


async def _debit(store: FakeStore) -> int:
    """Both debit forms, through the wrapper's own functions (the one place the gate is asked)."""
    bucket = make_bucket(store, "q1")
    adapter = _adapter(lambda _k: bucket)
    await er._debit(adapter, rb.Cost(1, 100), "query")
    er._debit_threadsafe(adapter, rb.Cost(1, 100), "query")
    await asyncio.sleep(0.05)
    await bucket.drain()
    return store.calls_by_op.get("DEBIT", 0)


async def _until(predicate: Any) -> None:  # noqa: ANN401
    assert await until(predicate, 20.0), "the condition never came true"  # the limit only ends a hang


async def test_start_up_completes_with_the_store_down_and_binds_later() -> None:
    cfg, store = _Config(), FakeStore()
    binding = query_rate.QueryRateBinding(cfg, logging.getLogger("t"), retry_s=0.02)
    done_without_waiting(binding.start())  # returns at once, though the first read has not come back: it happens in the background
    await _until(lambda: len(cfg.reads) >= 2)  # and is retried
    assert not binding.bound and not fleet_breaker.install_secret_bound()
    assert await _debit(store) == 0
    assert rb.METRICS[SKIPPED] == 2  # both debit forms, counted

    cfg.fail, cfg.value = False, SECRET  # the store comes back
    await _until(lambda: binding.bound)
    assert fleet_breaker.install_secret_bound()
    assert await _debit(store) == 2
    assert rb.METRICS[SKIPPED] == 2
    assert cfg.creates == 0  # read-only, always
    assert all(r["use_cache"] is False and r["raise_on_error"] for r in cfg.reads)
    await binding.close()


async def test_start_up_does_not_wait_for_a_store_that_never_answers() -> None:
    """Order, not a stopwatch: ``start`` returns while the store read is still pending."""

    class Hanging(_Config):
        def __init__(self) -> None:
            super().__init__()
            self.release = asyncio.Event()

        async def get_config(self, *_a: Any, **_k: Any) -> Any:  # noqa: ANN401
            await self.release.wait()

    cfg = Hanging()
    binding = query_rate.QueryRateBinding(cfg, logging.getLogger("t"), retry_s=0.02)
    done_without_waiting(binding.start())  # start-up that awaited the read would suspend here and fail
    assert not binding.bound
    cfg.release.set()
    await binding.close()


@pytest.mark.parametrize("stored", [None, "short", 12345])
async def test_an_absent_or_malformed_secret_is_never_created(stored: Any) -> None:  # noqa: ANN401
    cfg = _Config()
    cfg.fail, cfg.value = False, stored
    binding = query_rate.QueryRateBinding(cfg, logging.getLogger("t"), retry_s=0.02)
    await binding.start()
    await _until(lambda: len(cfg.reads) >= 3)
    assert not binding.bound and not fleet_breaker.install_secret_bound()
    assert cfg.creates == 0
    await binding.close()
    assert binding._task is None


async def test_negative_without_the_gate_debits_go_out_with_the_wrong_key() -> None:
    """Control: with no gate (the indexing service's setting) the same debits reach the store before any secret is bound."""
    store = FakeStore()
    rb.set_debit_gate(None)
    assert await _debit(store) == 2
    assert rb.METRICS[SKIPPED] == 0


async def test_a_store_that_is_not_bound_is_named_apart_from_the_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(query_rate, "_store_bound", lambda: False)
    fleet_breaker.bind_install_secret(SECRET)
    rb.set_debit_gate(query_rate.debit_gate)
    assert await _debit(FakeStore()) == 0
    assert rb.METRICS["embed_rate_debit_skipped_total{reason=no_store}"] == 2


async def test_a_missing_store_is_counted_under_its_reason_once_per_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no store bound, looking the bucket up raises before any debit is built; the reason-labelled counter must still count the
    attempt, exactly once (the gate is asked before the lookup, and nowhere else)."""
    monkeypatch.setattr(query_rate, "_store_bound", lambda: False)
    fleet_breaker.bind_install_secret(SECRET)
    rb.set_debit_gate(query_rate.debit_gate)

    def no_store(_key: Any) -> Any:  # noqa: ANN401
        raise rb.RateBucketStoreError("no fleet store")

    adapter = _adapter(no_store)
    await er._debit(adapter, rb.Cost(1, 100), "query")
    er._debit_threadsafe(adapter, rb.Cost(1, 100), "query")
    assert rb.METRICS["embed_rate_debit_skipped_total{reason=no_store}"] == 2
    assert rb.METRICS["embed_rate_debits_skipped_total"] == 0  # not counted a second time as a lookup failure


async def test_a_failed_bind_is_one_text_free_failure_record(caplog: pytest.LogCaptureFixture) -> None:
    """The binding is where a failed read is handled: one structured record, the class in a field and no error text."""
    cfg = _Config()  # every read raises "store down"
    logger = logging.getLogger("embed_rate_bind_test")
    with caplog.at_level(logging.DEBUG, logger="embed_rate_bind_test"):
        assert await query_rate.QueryRateBinding(cfg, logger).attempt() is False
    records = [r for r in caplog.records if r.name == "embed_rate_bind_test"]
    failure_line(records, "embed_rate.query_bind_failed", "unavailable", logging.WARNING, "store down")


async def test_a_failed_redis_config_read_binds_no_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """A configuration read that fails must not read as "nothing stored": the binding would settle on the environment's Redis and
    never look again. It stays unbound and retries; once the read succeeds it binds the configured one."""
    opened: list[Any] = []

    async def open_store(_log: Any, redis_config: Any) -> tuple[Any, Any]:  # noqa: ANN401
        opened.append(redis_config)
        return object(), None

    class Config(_Config):
        def __init__(self) -> None:
            super().__init__()
            self.redis_down = True
            self.redis_reads: list[bool] = []

        async def get_redis_config(self, *, raise_on_error: bool = False) -> str:
            self.redis_reads.append(raise_on_error)
            if self.redis_down and raise_on_error:
                raise ConnectionError("configuration store down")
            return "env-default-redis" if self.redis_down else "configured-redis"

    cfg = Config()
    cfg.fail, cfg.value = False, SECRET
    monkeypatch.setattr(query_rate, "_store_bound", lambda: bool(opened))
    monkeypatch.setattr(query_rate, "open_fleet_redis", open_store)
    monkeypatch.setattr(query_rate, "bind_fleet_redis", lambda _fleet: None)
    binding = query_rate.QueryRateBinding(cfg, logging.getLogger("t"), retry_s=0.01)
    assert await binding.attempt() is False
    assert opened == [] and cfg.redis_reads == [True]  # asked to raise, and nothing was bound from the environment
    cfg.redis_down = False
    assert await binding.attempt() is True
    assert opened == ["configured-redis"]


async def test_a_failing_gate_skips_and_never_raises() -> None:
    def broken() -> str | None:
        raise RuntimeError("boom")

    rb.set_debit_gate(broken)
    assert await _debit(FakeStore()) == 0
    assert rb.METRICS["embed_rate_debit_skipped_total{reason=gate_error}"] == 2


def test_the_query_service_installs_the_binding_and_never_creates_the_secret() -> None:
    src = (Path(__file__).resolve().parents[2] / "app" / "query_main.py").read_text()
    assert "QueryRateBinding" in src and "set_home_loop" in src
    assert "load_install_secret" not in src and "create_config_if_absent" not in src
