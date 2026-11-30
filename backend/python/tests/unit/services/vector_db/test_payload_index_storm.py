"""Many writers meeting a collection whose payload indexes are unobserved, expired or failing must not each ask the store.

Each CreateFieldIndex is an update on Qdrant that takes the collection's segment locks; hundreds of them at once against a
large collection stalled searches. One ensure runs per collection at a time, an index the store reports is never created
again, and a failing store is asked a bounded number of times over time.
"""

import asyncio

import pytest

from app.services.vector_db.collection_registry import _IndexRetryBackoff
from tests.unit.services.vector_db.test_payload_index_reads import (
    ALL,
    CTX,
    FENCE,
    _registry,
    _Store,
)

WRITERS = 200


def _network(store: _Store, delay: float = 0.005) -> _Store:
    """Make every store call take time, as a call over the network does: a mock answers without ever yielding, so
    the writers would run one after the other and never meet."""
    for call in (store.vdb.existing_payload_indexes, store.vdb.create_index, store.vdb.get_collection_info):
        inner = call.side_effect

        async def slow(*args: object, _inner: object = inner, **kwargs: object) -> object:
            await asyncio.sleep(delay)
            result = _inner(*args, **kwargs)
            return await result if asyncio.iscoroutine(result) else result

        call.side_effect = slow
    return store


async def _all_write(registry) -> None:
    await asyncio.gather(*(registry.ensure_collection(CTX, embedding_size=8) for _ in range(WRITERS)))


async def test_writers_meeting_a_stale_cache_create_nothing_when_every_index_exists() -> None:
    store = _network(_Store(indexed=ALL))
    registry, _ = _registry(store)
    await _all_write(registry)
    assert store.vdb.create_index.await_count == 0
    assert store.vdb.existing_payload_indexes.await_count <= 1
    # And again after the existence entry expires, as every TTL does: the complete observation answers.
    registry._existence.invalidate("records")
    await _all_write(registry)
    assert store.vdb.create_index.await_count == 0
    assert store.vdb.existing_payload_indexes.await_count <= 1


async def test_writers_arriving_together_create_each_missing_index_once() -> None:
    store = _network(_Store(indexed=ALL - FENCE))
    registry, _ = _registry(store)
    await _all_write(registry)
    assert sorted(store.created) == sorted(FENCE)
    assert store.vdb.existing_payload_indexes.await_count <= 1
    assert registry.fence_ready("records")


async def test_a_failing_create_is_not_repeated_by_every_writer_that_arrives_with_it() -> None:
    store = _network(_Store())
    store.down = True
    registry, _ = _registry(store)
    await _all_write(registry)
    assert len(store.created) <= len(ALL)  # one run, one attempt per field, not WRITERS of them
    assert not registry.fence_ready("records")  # a fence field still missing keeps the collection fenced


async def test_a_failing_store_is_asked_a_bounded_number_of_times_over_two_hours() -> None:
    store = _Store()
    store.down = True
    registry, now = _registry(store)
    seen = 0
    for second in range(0, 7200, 5):  # a writer every 5 s, with 20 more on every tick
        now[0] = float(second)
        await asyncio.gather(*(registry.ensure_collection(CTX, embedding_size=8) for _ in range(20)))
        await asyncio.gather(*list(registry._index_retries.values()))
        registry._existence.invalidate("records")  # the TTL expiry
        seen += 1
    # Waits are 60, 120, 240, 480 s, then 900 s at most with jitter keeping at least half: 4 ramp-up runs then one per
    # 450 s or more. Each run asks once per missing field.
    runs = 5 + 7200 // 450
    assert seen == 1440
    assert len(store.created) <= runs * len(ALL)
    assert not registry.fence_ready("records")


async def test_a_cancelled_writer_does_not_stop_the_run_the_others_wait_for() -> None:
    store = _Store()
    gate = asyncio.Event()
    real = store.vdb.existing_payload_indexes.side_effect

    async def slow(name: str, fields: dict) -> object:
        await gate.wait()
        return await real(name, fields)

    store.vdb.existing_payload_indexes.side_effect = slow
    registry, _ = _registry(store)
    first = asyncio.ensure_future(registry._ensure_payload_indexes("records"))
    second = asyncio.ensure_future(registry._ensure_payload_indexes("records"))
    await asyncio.sleep(0)
    first.cancel()
    gate.set()
    await second
    assert set(store.created) == ALL
    assert store.vdb.existing_payload_indexes.await_count == 1


@pytest.mark.parametrize("draw", [0.0, 0.5, 0.999])
def test_the_wait_before_the_next_attempt_is_jittered_within_bounds(draw: float) -> None:
    now = [100.0]
    backoff = _IndexRetryBackoff(base_seconds=60, max_seconds=900, clock=lambda: now[0], rng=lambda: draw)
    backoff.failed("c")
    wait = backoff._next_at["c"] - 100.0
    assert 30.0 <= wait <= 60.0
    assert wait == pytest.approx(60 * (1 - 0.5 * draw))
    for _ in range(40):
        backoff.failed("c")
    assert 450.0 <= backoff._next_at["c"] - 100.0 <= 900.0
