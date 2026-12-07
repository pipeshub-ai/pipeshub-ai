"""The query service and the install secret: it reads the secret, never creates it, and a missing secret or store never
stops start-up or a query. Query debits are skipped (and counted) until both are bound, then go out."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest

from app.services.llm_gateway import fleet_breaker, query_rate
from app.services.llm_gateway import rate_bucket as rb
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
def _unbound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fleet_breaker, "_install_secret", b"unbound-install-secret")
    monkeypatch.setattr(fleet_breaker, "_install_secret_bound", False)
    monkeypatch.setattr(query_rate, "_store_bound", lambda: True)  # the store has its own tests; this is about the secret
    monkeypatch.setattr(rb, "_debit_gate", None)
    rb.METRICS.clear()
    yield
    rb.set_debit_gate(None)


async def _debit(store: FakeStore) -> int:
    bucket = make_bucket(store, "q1")
    await bucket.debit(rb.Cost(1, 100), kind="query")
    bucket.debit_threadsafe(rb.Cost(1, 100), kind="query")
    await asyncio.sleep(0.05)
    await bucket.drain()
    return store.calls_by_op.get("DEBIT", 0)


async def _until(predicate: Any, seconds: float = 3.0) -> None:  # noqa: ANN401
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_start_up_completes_with_the_store_down_and_binds_later() -> None:
    cfg, store = _Config(), FakeStore()
    binding = query_rate.QueryRateBinding(cfg, logging.getLogger("t"), retry_s=0.02)
    await asyncio.wait_for(binding.start(), 1.0)  # returns at once: the first read happens in the background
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
