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


@pytest.fixture(autouse=True)
def _scope_fields_off(monkeypatch: pytest.MonkeyPatch) -> None:
    # Written for the membership arrays and the base index set alone; scope fields (on by default) add a scope write per sync and their
    # own indexes, covered in tests/permissions and test_scope_fields_*.
    monkeypatch.setattr("app.services.permissions.mode.SCOPE_FIELDS_ON", False)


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


async def _blocked_read(store: _Store) -> asyncio.Event:
    """Hold the answer of every run's schema read (taken when it is asked) until the returned event is set."""
    gate = asyncio.Event()
    real = store.vdb.existing_payload_indexes.side_effect

    async def read(name: str, fields: dict) -> object:
        answer = await real(name, fields)
        await gate.wait()
        return answer

    store.vdb.existing_payload_indexes.side_effect = read
    return gate


async def test_a_caller_after_a_drop_does_not_join_the_run_of_the_dropped_collection() -> None:
    """The run that began on the old collection read its schema as 'all present'; the new collection has none."""
    store = _Store(indexed=ALL)
    gate = await _blocked_read(store)
    registry, _ = _registry(store)
    old = asyncio.ensure_future(registry._ensure_payload_indexes("records"))
    for _ in range(3):
        await asyncio.sleep(0)
    store.indexed.clear()  # dropped and made again, empty
    registry._indexed.forget("records")  # what a drop and a recreate do
    new = asyncio.ensure_future(registry._ensure_payload_indexes("records"))
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(old, new)
    assert set(store.created) == ALL, "the new collection was left without its payload indexes"
    assert registry.fence_ready("records")


async def test_writes_after_a_drop_do_not_leave_the_new_collection_unindexed_with_the_fence_ready() -> None:
    store = _Store(indexed=ALL)
    gate = await _blocked_read(store)
    registry, _ = _registry(store)
    old = asyncio.ensure_future(registry._ensure_payload_indexes("records"))
    for _ in range(3):
        await asyncio.sleep(0)
    store.indexed.clear()
    registry._indexed.forget("records")
    new = asyncio.ensure_future(registry._ensure_payload_indexes("records"))
    gate.set()
    await asyncio.gather(old, new)
    registry._existence.mark("records", dimension=8)  # later writes hit the cache, as they do for the next 60 s
    await asyncio.gather(*(registry.ensure_collection(CTX, embedding_size=8) for _ in range(20)))
    assert store.indexed == set(ALL)


async def test_the_memory_tier_of_a_caller_that_joins_a_run_is_sent() -> None:
    from app.services.vector_db.models import MemoryTier

    store = _network(_Store())
    gate = await _blocked_read(store)
    registry, _ = _registry(store)
    first = asyncio.ensure_future(registry._ensure_payload_indexes("records"))
    for _ in range(3):
        await asyncio.sleep(0)
    joined = asyncio.ensure_future(registry._ensure_payload_indexes("records", memory=MemoryTier.COLD))
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(first, joined)
    tiers = {c.kwargs["field_schema"].get("memory") for c in store.vdb.create_index.await_args_list}
    assert tiers == {"cold"}


async def test_a_caller_on_another_event_loop_does_not_await_this_loops_run() -> None:
    import threading

    store = _network(_Store(indexed=ALL - FENCE), delay=0.05)
    registry, _ = _registry(store)
    first = asyncio.ensure_future(registry._ensure_payload_indexes("records"))
    await asyncio.sleep(0.01)
    errors: list[BaseException] = []

    def other_loop() -> None:
        try:
            asyncio.run(registry._ensure_payload_indexes("records"))
        except BaseException as e:
            errors.append(e)

    thread = threading.Thread(target=other_loop)
    thread.start()
    await asyncio.get_running_loop().run_in_executor(None, thread.join)
    await first
    assert errors == []


async def test_callers_on_each_loop_join_that_loops_run_however_the_loops_interleave() -> None:
    """Two loops make two runs (one schema read each); a later caller on the first loop joins its run, not a third."""
    import threading

    store = _Store(indexed=ALL)
    registry, _ = _registry(store)
    entered = [threading.Event(), threading.Event()]
    release = threading.Event()
    reads = 0
    real = store.vdb.existing_payload_indexes.side_effect

    async def read(name: str, fields: dict) -> object:
        nonlocal reads
        mine = reads
        reads += 1
        entered[mine].set()
        for _ in range(1000):  # bounded: a synchronisation failure fails the test instead of hanging it
            if release.is_set():
                break
            await asyncio.sleep(0.005)
        return await real(name, fields)

    store.vdb.existing_payload_indexes.side_effect = read
    loop = asyncio.get_running_loop()
    first = asyncio.ensure_future(registry._ensure_payload_indexes("records"))
    assert await loop.run_in_executor(None, entered[0].wait, 5)
    thread = threading.Thread(target=lambda: asyncio.run(registry._ensure_payload_indexes("records")))
    thread.start()
    assert await loop.run_in_executor(None, entered[1].wait, 5)
    again = asyncio.ensure_future(registry._ensure_payload_indexes("records"))  # first loop, its run still pending
    await asyncio.sleep(0.02)
    release.set()
    await asyncio.gather(first, again)
    await loop.run_in_executor(None, thread.join)
    assert reads == 2


async def test_the_shared_run_carries_no_requests_context() -> None:
    import contextvars

    seen: list[str | None] = []
    marker: contextvars.ContextVar[str | None] = contextvars.ContextVar("marker", default=None)
    store = _Store(indexed=ALL)
    real = store.vdb.existing_payload_indexes.side_effect

    async def read(name: str, fields: dict) -> object:
        seen.append(marker.get())
        return await real(name, fields)

    store.vdb.existing_payload_indexes.side_effect = read
    registry, _ = _registry(store)
    marker.set("first-callers-request")
    await registry._ensure_payload_indexes("records")
    assert seen == [None]


async def test_a_caller_that_joins_after_the_first_create_gives_its_tier_to_the_rest_only() -> None:
    """A tier that arrives mid-run goes on the creates not yet sent. The index already created keeps the store's
    default placement and is not sent again: re-sending it with other params would rebuild it."""
    from app.services.vector_db.models import MemoryTier

    store = _Store()
    sent = asyncio.Event()
    release = asyncio.Event()
    real = store.vdb.create_index.side_effect

    async def create(collection_name: str, field_name: str, field_schema: dict) -> None:
        sent.set()
        await release.wait()
        await real(collection_name=collection_name, field_name=field_name, field_schema=field_schema)

    store.vdb.create_index.side_effect = create
    registry, _ = _registry(store)
    first = asyncio.ensure_future(registry._ensure_payload_indexes("records"))
    await sent.wait()  # the run has sent its first create, without a tier
    joined = asyncio.ensure_future(registry._ensure_payload_indexes("records", memory=MemoryTier.COLD))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, joined)
    tiers = [c.kwargs["field_schema"].get("memory") for c in store.vdb.create_index.await_args_list]
    assert tiers[0] is None and set(tiers[1:]) == {"cold"}
    assert sorted(store.created) == sorted(ALL), "every index is created exactly once"


async def test_a_new_collections_keyword_indexes_are_created_on_disk() -> None:
    store = _Store()
    registry, _ = _registry(store)
    await registry._ensure_payload_indexes("records", new_collection=True)
    schemas = [c.kwargs["field_schema"] for c in store.vdb.create_index.await_args_list]
    assert schemas and all(s.get("on_disk") is True for s in schemas if s.get("type") == "keyword")
    assert all("on_disk" not in s for s in schemas if s.get("type") != "keyword")


async def test_indexes_ensured_on_an_existing_collection_keep_the_default_placement() -> None:
    # A presence read that fails makes the ensure create every index: re-sent with on_disk, an index already in memory
    # would move to disk, so only a new collection's creates carry it.
    store = _Store()
    registry, _ = _registry(store)
    await registry._ensure_payload_indexes("records")
    schemas = [c.kwargs["field_schema"] for c in store.vdb.create_index.await_args_list]
    assert schemas and all("on_disk" not in s and "memory" not in s for s in schemas)


async def test_a_chosen_tier_wins_over_the_new_collection_default() -> None:
    from app.services.vector_db.models import MemoryTier

    store = _Store()
    registry, _ = _registry(store)
    await registry._ensure_payload_indexes("records", memory=MemoryTier.PINNED, new_collection=True)
    schemas = [c.kwargs["field_schema"] for c in store.vdb.create_index.await_args_list]
    assert schemas and all(s.get("memory") == "pinned" and "on_disk" not in s for s in schemas)


async def test_a_retry_after_a_failed_create_keeps_the_new_collections_placement() -> None:
    # The first ensure of a new collection fails part-way; the backoff's retry runs without new_collection and must
    # still place the indexes left on disk, without sending again the ones already made.
    store = _Store()
    registry, _ = _registry(store)
    real_create = store.vdb.create_index.side_effect
    calls = [0]

    async def fail_third(**kwargs: object) -> None:
        calls[0] += 1
        if calls[0] == 3:
            raise RuntimeError("refused")
        await real_create(**kwargs)

    store.vdb.create_index.side_effect = fail_third
    await registry._ensure_payload_indexes("records", new_collection=True)
    first = [c.kwargs["field_name"] for c in store.vdb.create_index.await_args_list]
    store.vdb.create_index.reset_mock()

    await registry._retry_payload_indexes("records")

    retried = store.vdb.create_index.await_args_list
    assert [c.kwargs["field_name"] for c in retried] == [first[2]], "only the failed index is sent again"
    schema = retried[0].kwargs["field_schema"]
    assert schema.get("on_disk") is True or schema.get("type") != "keyword"
    assert "records" not in registry._pending_placement, "kept only until every index exists"


async def test_a_dropped_collection_does_not_pass_its_placement_to_the_next_one() -> None:
    store = _Store()
    store.down = True
    registry, _ = _registry(store)
    await registry._ensure_payload_indexes("records", new_collection=True)
    registry._indexed.forget("records")  # dropped and created again by someone else: an existing collection now
    store.down = False
    store.vdb.create_index.reset_mock()

    await registry._ensure_payload_indexes("records")

    schemas = [c.kwargs["field_schema"] for c in store.vdb.create_index.await_args_list]
    assert schemas and all("on_disk" not in s for s in schemas)
