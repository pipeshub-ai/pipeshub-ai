"""The entity index's payload indexes: only the missing ones are created, one run at a time, per collection and drop."""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.transformers.entity_vectorstore import EntityVectorStore

FIELDS = 12


def _store(present: frozenset[str] | None, delay: float = 0.005) -> EntityVectorStore:
    store = object.__new__(EntityVectorStore)
    store.logger = logging.getLogger("entity-index-storm")
    store._index_ensures, store._drops, store._pending_placement = {}, 0, {}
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
        except BaseException as e:
            errors.append(e)

    thread = threading.Thread(target=other_loop)
    thread.start()
    await asyncio.get_running_loop().run_in_executor(None, thread.join)
    await first
    assert errors == [] and store._state["present"] == set(every)


async def test_the_shared_run_carries_no_requests_context() -> None:
    """Collection-level work shared by every caller must not run under the first caller's org or unit of work."""
    import contextvars

    seen: list[str | None] = []
    marker: contextvars.ContextVar[str | None] = contextvars.ContextVar("marker", default=None)
    store = _store(frozenset())

    async def existing(name: str, fields: dict) -> frozenset[str]:
        seen.append(marker.get())
        return frozenset()

    store.vector_db_service.existing_payload_indexes = AsyncMock(side_effect=existing)
    marker.set("first-callers-request")
    await store._ensure_payload_indexes("entities")
    assert seen == [None]


async def test_an_unreachable_store_is_not_asked_for_every_create() -> None:
    from unittest.mock import MagicMock

    store = _store(frozenset())
    store.vector_db_service.transient_search_error = MagicMock(return_value=None)
    store.vector_db_service.existing_payload_indexes = AsyncMock(side_effect=TimeoutError("deadline exceeded"))
    with pytest.raises(TimeoutError):
        await store._ensure_payload_indexes("entities")
    assert store.vector_db_service.create_index.await_count == 0


async def test_a_create_that_times_out_stops_the_rest() -> None:
    from unittest.mock import MagicMock

    store = _store(frozenset())
    store.vector_db_service.transient_search_error = MagicMock(return_value=None)
    store.vector_db_service.create_index = AsyncMock(side_effect=TimeoutError("deadline exceeded"))
    with pytest.raises(TimeoutError):
        await store._ensure_payload_indexes("entities")
    assert store.vector_db_service.create_index.await_count == 1


async def test_an_outage_during_the_ensure_reaches_the_caller_so_initialization_is_not_recorded_as_done() -> None:
    from unittest.mock import MagicMock

    store = _store(frozenset())
    store.vector_db_service.transient_search_error = MagicMock(return_value=None)
    store.vector_db_service.create_index = AsyncMock(side_effect=TimeoutError("deadline exceeded"))
    with pytest.raises(TimeoutError):
        await store._ensure_payload_indexes("entities")
    assert store._index_ensures == {}  # nothing is left behind, so the next call runs again
    store.vector_db_service.create_index = AsyncMock()
    await store._ensure_payload_indexes("entities")
    assert store.vector_db_service.create_index.await_count == FIELDS


async def test_an_init_retry_places_the_indexes_a_new_collection_still_lacks() -> None:
    # The first ensure of a new collection leaves an index missing; the next init sees an existing collection and
    # ensures without placement, yet the index left must still get the new collection's placement.
    store = _store(frozenset())
    real_create = store.vector_db_service.create_index.side_effect
    calls = [0]

    async def fail_second(**kwargs: object) -> None:
        calls[0] += 1
        if calls[0] == 2:
            raise RuntimeError("refused")
        await real_create(**kwargs)

    store.vector_db_service.create_index.side_effect = fail_second
    store.vector_db_service.transient_search_error = lambda e: None
    store._pending_placement["entities"] = (store._drops, {"on_disk": True})  # as _create_collection records it
    await store._ensure_payload_indexes("entities")
    assert "entities" in store._pending_placement
    store.vector_db_service.create_index.reset_mock()

    await store._ensure_payload_indexes("entities")

    retried = store.vector_db_service.create_index.await_args_list
    assert len(retried) == 1 and retried[0].kwargs["field_schema"].get("on_disk") is True
    assert "entities" not in store._pending_placement, "kept only until every index exists"


async def test_a_drop_ends_the_pending_placement() -> None:
    store = _store(frozenset())
    store._pending_placement["entities"] = (store._drops, {"on_disk": True})
    store._drops += 1  # dropped: the collection now under the name is not the new one
    await store._ensure_payload_indexes("entities")
    assert all("on_disk" not in c.kwargs["field_schema"] for c in store.vector_db_service.create_index.await_args_list)


async def test_a_configured_tier_wins_over_the_disk_default_on_create(monkeypatch) -> None:
    from app.services.vector_db.models import VectorCollectionInfo

    monkeypatch.setenv("VECTOR_MEMORY_PAYLOAD_INDEXES", "pinned")
    store = _store(frozenset())
    store._embedding_size = 2
    store._capabilities = type("Caps", (), {"supports_sparse_vectors": False})()
    store.config_service = AsyncMock()
    store._dense_embeddings = None
    store._guard = lambda: AsyncMock()
    store.vector_db_service.create_collection = AsyncMock()
    store.vector_db_service.get_collection_info = AsyncMock(return_value=VectorCollectionInfo(name="entities", exists=True))
    monkeypatch.setattr(
        "app.modules.transformers.entity_vectorstore.CollectionPinStore",
        lambda *a, **k: type("P", (), {"now": lambda self: 0.0})(),
    )
    await store._create_collection("entities")
    schemas = [c.kwargs["field_schema"] for c in store.vector_db_service.create_index.await_args_list]
    assert schemas and all(s.get("memory") == "pinned" and "on_disk" not in s for s in schemas)


async def test_a_bare_ensure_that_started_first_still_places_a_new_collections_indexes() -> None:
    # A writer's ensure can start on the collection before its creator gets to its own; the creates that run after
    # the creator recorded the placement carry it. The run is held inside its schema read until then.
    store = _store(frozenset())
    entered, release = asyncio.Event(), asyncio.Event()

    async def held_read(name: str, fields: dict) -> frozenset[str]:
        entered.set()
        await release.wait()
        return frozenset()

    store.vector_db_service.existing_payload_indexes.side_effect = held_read
    bare = asyncio.ensure_future(store._ensure_payload_indexes("entities"))
    await entered.wait()
    store._pending_placement["entities"] = (store._drops, {"on_disk": True})
    creator = asyncio.ensure_future(store._ensure_payload_indexes("entities"))  # joins the running task
    release.set()
    await asyncio.gather(bare, creator)
    schemas = [c.kwargs["field_schema"] for c in store.vector_db_service.create_index.await_args_list]
    assert len(schemas) == FIELDS and all(s.get("on_disk") is True for s in schemas)
    assert "entities" not in store._pending_placement


async def test_a_run_whose_collection_was_replaced_creates_nothing_on_the_replacement() -> None:
    store = _store(frozenset())
    entered, release = asyncio.Event(), asyncio.Event()

    async def held_read(name: str, fields: dict) -> frozenset[str]:
        entered.set()
        await release.wait()
        return frozenset()

    store.vector_db_service.existing_payload_indexes.side_effect = held_read
    old = asyncio.ensure_future(store._ensure_payload_indexes("entities"))
    await entered.wait()
    store._drops += 1  # reset_collection dropped and recreated it while the run read the old schema
    release.set()
    await old
    store.vector_db_service.create_index.assert_not_awaited()


async def test_a_failed_read_on_an_existing_collection_sends_nothing() -> None:
    store = _store(frozenset())
    store.vector_db_service.existing_payload_indexes.side_effect = ValueError("HTTP 500")
    store.vector_db_service.transient_search_error = MagicMock(return_value=None)
    await store._ensure_payload_indexes("entities")
    store.vector_db_service.create_index.assert_not_awaited()


async def test_a_failed_read_on_a_new_collection_creates_every_index_with_its_placement() -> None:
    store = _store(frozenset())
    store.vector_db_service.existing_payload_indexes.side_effect = ValueError("HTTP 500")
    store.vector_db_service.transient_search_error = MagicMock(return_value=None)
    store._pending_placement["entities"] = (store._drops, {"on_disk": True})
    await store._ensure_payload_indexes("entities")
    schemas = [c.kwargs["field_schema"] for c in store.vector_db_service.create_index.await_args_list]
    assert len(schemas) == FIELDS and all(s.get("on_disk") is True for s in schemas)


async def test_a_collection_another_replica_created_keeps_its_indexes_placement(monkeypatch) -> None:
    # Our create lost the race; the indexes are the other replica's. A failed read then sends nothing, rather than
    # re-sending them with this replica's placement.
    from app.services.vector_db.models import VectorCollectionInfo

    store = _store(frozenset())
    store._embedding_size = 2
    store._capabilities = type("Caps", (), {"supports_sparse_vectors": False})()
    store.config_service = AsyncMock()
    store._dense_embeddings = None
    store._guard = lambda: AsyncMock()
    store.vector_db_service.create_collection = AsyncMock(side_effect=RuntimeError("already exists"))
    store.vector_db_service.get_collection_info = AsyncMock(
        return_value=VectorCollectionInfo(name="entities", exists=True, dense_dimension=2)
    )
    store.vector_db_service.existing_payload_indexes.side_effect = ValueError("HTTP 500")
    store.vector_db_service.transient_search_error = MagicMock(return_value=None)
    monkeypatch.setattr(
        "app.modules.transformers.entity_vectorstore.CollectionPinStore",
        lambda *a, **k: type("P", (), {"now": lambda self: 0.0})(),
    )
    await store._create_collection("entities")
    store.vector_db_service.create_index.assert_not_awaited()
    assert "entities" not in store._pending_placement
