"""Embedding clients are built in worker threads (a decorator may build them in ``asyncio.to_thread``) and called from threads:
building does no I/O, and debits from many threads reach the home loop without blocking them."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

from app.services.llm_gateway import embed_rate as er
from app.services.llm_gateway import rate_bucket as rb
from tests.support.rate_bucket_fakes import FakeStore, make_bucket, run_virtual
from tests.unit.services.llm_gateway.embed_rate_support import WireEmbeddings, World

if TYPE_CHECKING:
    import pytest


async def test_a_client_built_in_a_worker_thread_does_no_io_and_binds_on_first_use() -> None:
    built_on: list[int] = []

    def build() -> er.RateLimitedEmbeddings:
        built_on.append(threading.get_ident())
        client = WireEmbeddings()
        adapter = er.EmbeddingRateAdapter("openAI", {"apiKey": "k"}, "m", client, registry=rb.LimitsRegistry(), bucket_factory=_forbidden)
        return er.RateLimitedEmbeddings(client, adapter)

    wrapper = await asyncio.to_thread(build)
    assert built_on[0] != threading.get_ident()
    assert er.embed_limiter_of(wrapper) is wrapper._pipeshub_rate_adapter


def _forbidden(key: rb.BucketKey) -> object:
    raise AssertionError("building a client must not build or touch a bucket")


def test_debits_from_eight_threads_all_reach_the_home_loop_and_none_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    # the token estimate builds a tokenizer on first use, and eight threads do it at once: not what this test is about
    monkeypatch.setattr(er, "_token_estimate", lambda text: len(text))
    async def main() -> int:
        store = FakeStore()
        loop = asyncio.get_running_loop()
        client = WireEmbeddings()
        registry = rb.LimitsRegistry()
        adapter = er.EmbeddingRateAdapter("openAI", {"apiKey": "k"}, "m", client, registry=registry)
        bucket = make_bucket(store, "p0", rb.RateLimits(rpm=60_000), registry=registry, key=adapter.key)
        adapter._bucket_factory = lambda key: bucket
        wrapper = er.RateLimitedEmbeddings(client, adapter)

        def worker() -> None:
            for _ in range(10):
                wrapper.embed_documents(["x"])  # returns at once: the debit is posted, not awaited

        with ThreadPoolExecutor(8) as pool:
            futures = [loop.run_in_executor(pool, worker) for _ in range(8)]
            await asyncio.gather(*futures)
        await bucket.drain()
        return store.calls_by_op.get("DEBIT", 0)

    debits = run_virtual(main)
    assert debits == 80  # 8 threads x 10 calls, one request each, none lost


def test_with_no_home_loop_a_threaded_debit_is_a_counted_skip_not_an_exception() -> None:
    rb.set_home_loop(None)
    world = World(WireEmbeddings())
    before = rb.METRICS["embed_rate_debits_skipped_total"]
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            world.wrapper.embed_documents(["x"])
        except BaseException as e:
            errors.append(e)

    # a recording bucket would take the debit; use the real one so the missing loop is what refuses
    world.adapter._bucket_factory = lambda key: rb.RateBucket(key, _NoEngine(), world.registry)
    t = threading.Thread(target=worker)
    t.start()
    t.join()
    assert errors == []
    assert rb.METRICS["embed_rate_debits_skipped_total"] > before


class _NoEngine:
    batch_writes = False

    async def call(self, key: rb.BucketKey, args: dict[str, str]) -> rb.Reply:
        raise AssertionError("no store call expected")
