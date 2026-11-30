"""The entity index's payload indexes: only the missing ones are created, one run at a time, per collection and drop."""

import asyncio
import logging
from unittest.mock import AsyncMock

from app.modules.transformers.entity_vectorstore import EntityVectorStore

FIELDS = 9


def _store(present: frozenset[str] | None, delay: float = 0.005) -> EntityVectorStore:
    store = object.__new__(EntityVectorStore)
    store.logger = logging.getLogger("entity-index-storm")
    store._index_ensures, store._drops = {}, 0
    svc = AsyncMock()
    state = {"present": set(present or ())}

    async def existing(name: str, fields: dict) -> frozenset[str] | None:
        await asyncio.sleep(delay)
        return None if present is None else frozenset(state["present"] & set(fields))

    async def create(collection_name: str, field_name: str, field_schema: dict) -> None:
        await asyncio.sleep(delay)
        state["present"].add(field_name)

    svc.existing_payload_indexes = AsyncMock(side_effect=existing)
    svc.create_index = AsyncMock(side_effect=create)
    store.vector_db_service = svc
    store._state = state
    return store


async def _all_fields() -> frozenset[str]:
    probe = _store(frozenset())
    await probe._ensure_payload_indexes("entities")
    return frozenset(probe._state["present"])


async def test_an_entity_index_that_has_every_payload_index_creates_none() -> None:
    every = await _all_fields()
    assert len(every) == FIELDS
    store = _store(every)
    await asyncio.gather(*(store._ensure_payload_indexes("entities") for _ in range(50)))
    assert store.vector_db_service.create_index.await_count == 0
    assert store.vector_db_service.existing_payload_indexes.await_count == 1


async def test_only_the_missing_entity_indexes_are_created_once_for_concurrent_callers() -> None:
    every = await _all_fields()
    missing = sorted(every)[:2]
    store = _store(every - set(missing))
    await asyncio.gather(*(store._ensure_payload_indexes("entities") for _ in range(50)))
    assert sorted(c.kwargs["field_name"] for c in store.vector_db_service.create_index.await_args_list) == missing


async def test_a_store_that_cannot_tell_gets_every_entity_index_created() -> None:
    store = _store(None)
    await store._ensure_payload_indexes("entities")
    assert store.vector_db_service.create_index.await_count == FIELDS


async def test_a_store_built_without_init_still_ensures_its_indexes() -> None:
    """Test doubles are made with ``object.__new__``; the ensure must not depend on state only ``__init__`` sets."""
    store = _store(frozenset())
    del store.__dict__["_index_ensures"]
    store.__dict__.pop("_drops", None)
    await store._ensure_payload_indexes("entities")
    assert store.vector_db_service.create_index.await_count == FIELDS


async def test_a_caller_after_a_drop_does_not_adopt_a_read_taken_before_it() -> None:
    """The run's schema read answered for the dropped collection ('all present'); the new one has none."""
    every = await _all_fields()
    store = _store(every)
    reading, gate = asyncio.Event(), asyncio.Event()
    real = store.vector_db_service.existing_payload_indexes.side_effect

    async def read(name: str, fields: dict) -> frozenset[str]:
        reading.set()
        await gate.wait()
        return frozenset(every)

    store.vector_db_service.existing_payload_indexes.side_effect = read
    old = asyncio.ensure_future(store._ensure_payload_indexes("entities"))
    await reading.wait()
    store._drops += 1  # what _drop_collection does
    store._state["present"].clear()
    store.vector_db_service.existing_payload_indexes.side_effect = real
    new = asyncio.ensure_future(store._ensure_payload_indexes("entities"))
    await asyncio.sleep(0.05)
    gate.set()
    await asyncio.gather(old, new)
    assert store._state["present"] == set(every)


async def test_the_drop_advances_the_generation_again_once_the_collection_is_gone() -> None:
    """An ensure that began during the deletion must not be joined by the replacement's."""
    from unittest.mock import MagicMock, patch

    store = _store(frozenset())
    seen: list[int] = []

    async def delete(name: str) -> None:
        seen.append(store._drops)

    store.vector_db_service.delete_collection = AsyncMock(side_effect=delete)
    store.config_service = MagicMock()
    epochs = MagicMock()
    epochs.begin_reset = AsyncMock(return_value="t")
    epochs.confirm_reset = AsyncMock()
    with patch("app.modules.transformers.entity_vectorstore.CollectionPinStore") as pins:
        pins.return_value.epochs = epochs
        await store._drop_collection("entities")
    assert seen == [1] and store._drops == 2


async def test_a_caller_on_another_event_loop_does_not_await_this_loops_run() -> None:
    import threading

    every = await _all_fields()
    store = _store(frozenset(), delay=0.05)
    first = asyncio.ensure_future(store._ensure_payload_indexes("entities"))
    await asyncio.sleep(0.01)
    errors: list[BaseException] = []

    def other_loop() -> None:
        try:
            asyncio.run(store._ensure_payload_indexes("entities"))
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    thread = threading.Thread(target=other_loop)
    thread.start()
    await asyncio.get_running_loop().run_in_executor(None, thread.join)
    await first
    assert errors == [] and store._state["present"] == set(every)
