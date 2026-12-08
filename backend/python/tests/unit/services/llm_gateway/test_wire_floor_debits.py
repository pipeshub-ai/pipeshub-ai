"""The wire floor: embedding calls made outside an admission are charged to the provider key's bucket and never delayed."""

from __future__ import annotations

import asyncio

import pytest

from app.services.llm_gateway import embed_rate as er
from app.services.llm_gateway import rate_bucket as rb
from app.services.llm_gateway import wire
from tests.unit.services.llm_gateway.embed_rate_support import (
    RecordingBucket,
    WireEmbeddings,
    World,
)


def test_a_sync_documents_call_is_debited_as_index_load_before_and_after() -> None:
    world = World(WireEmbeddings(requests_per_call=3))
    assert world.wrapper.embed_documents(["a", "b"]) == [[0.0], [0.0]]
    kinds = [d[0] for d in world.bucket.debits]
    assert kinds == ["index", "index"]
    assert world.bucket.debits[0][1] == 1  # the expected cost goes first
    assert world.bucket.requests == 3  # then the two requests the wire counted beyond it


def test_a_query_is_debited_as_query_load() -> None:
    world = World(WireEmbeddings())
    world.wrapper.embed_query("hello")
    assert world.bucket.debits[0][0] == "query"
    assert world.bucket.requests == 1


async def test_async_calls_are_debited_the_same_way() -> None:
    rb.set_home_loop(asyncio.get_running_loop())
    try:
        world = World(WireEmbeddings(requests_per_call=2))
        await world.wrapper.aembed_documents(["a"])
        await world.wrapper.aembed_query("q")
        assert [d[0] for d in world.bucket.debits] == ["index", "index", "query", "query"]
        assert world.bucket.requests == 4
    finally:
        rb.set_home_loop(None)


async def test_a_failed_call_is_still_charged_and_the_error_propagates() -> None:
    rb.set_home_loop(asyncio.get_running_loop())
    try:
        world = World(WireEmbeddings(requests_per_call=2, fail=True))
        with pytest.raises(RuntimeError, match="provider refused"):
            await world.wrapper.aembed_documents(["a"])
        assert world.bucket.requests == 2  # what the provider counted, 429s included
    finally:
        rb.set_home_loop(None)


def test_nothing_is_debited_without_a_limit_and_no_bucket_is_built() -> None:
    world = World(WireEmbeddings(requests_per_call=2), limits=None)
    world.wrapper.embed_documents(["a"])
    world.wrapper.embed_query("q")
    assert world.bucket.debits == []
    assert world.builds == 0  # one registry lookup per call, no store, no bucket


def test_inside_an_admission_the_wrapper_only_counts_into_the_ticket() -> None:
    world = World(WireEmbeddings(requests_per_call=3))
    ticket = rb.Ticket(world.adapter.key, 1, rb.Cost(1, 10), 0.0)
    with er.admission_scope(ticket):
        assert er.current_admission() is ticket
        world.wrapper.embed_documents(["a", "b"])
    assert er.current_admission() is None
    assert ticket.wire_requests == 3  # the hooks counted every request into the ticket
    assert world.bucket.debits == []  # and nothing was debited on top of the ticket's own charge


async def test_the_ticket_count_follows_fan_out_tasks() -> None:
    world = World(WireEmbeddings(requests_per_call=5))
    ticket = rb.Ticket(world.adapter.key, 1, rb.Cost(1, 10), 0.0)
    with er.admission_scope(ticket):
        await world.wrapper.aembed_documents(["a"])
    assert ticket.wire_requests == 5


def test_requests_sent_from_worker_threads_are_counted() -> None:
    from concurrent.futures import ThreadPoolExecutor

    client = WireEmbeddings(requests_per_call=1)
    ticket = rb.Ticket(rb.BucketKey("t"), 1, rb.Cost(1, 1), 0.0)
    with er.admission_scope(ticket), ThreadPoolExecutor(8) as pool:
        import contextvars

        futures = [pool.submit(contextvars.copy_context().run, client.embed_documents, ["x"]) for _ in range(200)]
        for f in futures:
            f.result()
    assert ticket.wire_requests == 200  # no lost increment under contention


def test_the_wire_hooks_count_nothing_outside_a_counting_scope() -> None:
    client = WireEmbeddings()
    client.embed_documents(["a"])  # no counter set: the hook must not fail or leak into a later scope
    counter = er._FloorCount()
    with wire.count_requests(counter):
        client.embed_documents(["a"])
    assert counter.wire_requests == 1


def test_kwargs_and_unknown_attributes_pass_through() -> None:
    world = World(WireEmbeddings())
    assert world.wrapper.model == "m"  # an attribute of the wrapped client
    assert world.wrapper.client is world.wrapper._inner.client
    with pytest.raises(AttributeError):
        world.wrapper.no_such_attribute  # noqa: B018


def test_a_debit_that_cannot_reach_a_store_is_counted_and_never_raises() -> None:
    client = WireEmbeddings()
    registry = rb.LimitsRegistry()

    def no_store(key: rb.BucketKey) -> RecordingBucket:
        raise rb.RateBucketStoreError("no fleet Redis is bound in this process")

    adapter = er.EmbeddingRateAdapter("openAI", {"apiKey": "k"}, "m", client, registry=registry, bucket_factory=no_store)
    registry.set(adapter.key, rb.RateLimits(rpm=60))
    wrapper = er.RateLimitedEmbeddings(client, adapter)
    before = rb.METRICS["embed_rate_debits_skipped_total"]
    assert wrapper.embed_documents(["a"]) == [[0.0]]
    assert rb.METRICS["embed_rate_debits_skipped_total"] > before
