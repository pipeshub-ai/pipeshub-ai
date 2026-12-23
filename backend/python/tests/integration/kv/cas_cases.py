"""Compare-and-set contract, run by each backend's integration test against the real server.

``False`` means another writer changed the key; a backend failure must raise. A caller retries on ``False``, so an
outage reported as ``False`` would be retried as a race, and an outage reported as success would lose the write.
"""

import asyncio
import json

import pytest


async def check_conflict_is_false_and_value_is_kept(store, key: str) -> None:
    assert await store.get_raw(key) is None
    assert await store.compare_and_set(key, None, {"n": 1}) is True  # absent -> created
    first = await store.get_raw(key)
    assert json.loads(first) == {"n": 1}

    assert await store.compare_and_set(key, None, {"n": 2}) is False  # not absent any more
    assert await store.compare_and_set(key, b'{"n": 99}', {"n": 3}) is False  # stale expectation
    assert await store.get_raw(key) == first  # neither conflict wrote

    assert await store.compare_and_set(key, first, {"n": 4}) is True
    assert json.loads(await store.get_raw(key)) == {"n": 4}
    assert await store.compare_and_set(key, first, {"n": 5}) is False  # first is stale now


async def check_exactly_one_concurrent_writer_wins(store, key: str) -> None:
    assert await store.compare_and_set(key, None, {"n": 0}) is True
    seen = await store.get_raw(key)
    results = await asyncio.gather(*(store.compare_and_set(key, seen, {"n": i}) for i in range(1, 21)))
    assert results.count(True) == 1
    assert results.count(False) == 19


async def check_a_backend_failure_raises_not_false(unreachable_store, key: str) -> None:
    with pytest.raises(ConnectionError):
        await unreachable_store.compare_and_set(key, None, {"n": 1})
    with pytest.raises(ConnectionError):
        await unreachable_store.compare_and_set(key, b'{"n": 1}', {"n": 2})


async def check_a_guarded_write_needs_the_guard_in_the_same_operation(store, key: str, guard_key: str) -> None:
    """The key fence's contract: with ``guard=(guard_key, bytes)`` a write or delete lands only while the guard key holds
    exactly those bytes, compared by the backend in the same operation as the write (a Lua script, an etcd transaction,
    one SQL statement). A missing or changed guard key stops it, and nothing is written."""
    assert await store.compare_and_set(guard_key, None, {"fp": "A"}) is True
    guard = (guard_key, await store.get_raw(guard_key))

    assert await store.compare_and_set(key, None, {"n": 1}, guard=guard) is True  # absent -> created under the guard
    first = await store.get_raw(key)
    assert await store.compare_and_set(key, first, {"n": 2}, guard=guard) is True
    second = await store.get_raw(key)

    assert await store.compare_and_set(guard_key, guard[1], {"fp": "B"}) is True  # the fence moves
    assert await store.compare_and_set(key, second, {"n": 3}, guard=guard) is False
    assert await store.compare_and_delete(key, second, guard=guard) is False
    assert await store.compare_and_set(f"{key}-new", None, {"n": 1}, guard=guard) is False
    assert await store.get_raw(key) == second and await store.get_raw(f"{key}-new") is None

    moved = (guard_key, await store.get_raw(guard_key))
    assert await store.compare_and_delete(key, second, guard=moved) is True  # the current guard still works
    assert await store.get_raw(key) is None

    assert await store.compare_and_delete(guard_key, moved[1]) is True  # no guard key at all: refused, not "absent ok"
    assert await store.compare_and_set(key, None, {"n": 4}, guard=moved) is False
    assert await store.get_raw(key) is None
