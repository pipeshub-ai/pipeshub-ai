"""A record's first index does not list its points for strays: this run minted the virtual record id, so no older point exists under it
and the run wrote only blocks the record holds. The store is still made searchable once, as the sweep always did."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.modules.indexing.embed_resume import end_attempt, mark_fresh_vrid
from tests.support.in_memory_vector_db import InMemoryVectorDBService
from tests.support.index_world import COLL, VRID, Blob, index, make_store
from tests.support.log_capture import failure_line

if TYPE_CHECKING:
    from collections.abc import Iterator

TEXT = "alpha\n\nbeta\n\ngamma"


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    end_attempt()
    yield
    end_attempt()


async def _world() -> tuple[InMemoryVectorDBService, AsyncMock, AsyncMock]:
    from app.services.vector_db.models import CollectionConfig

    db = InMemoryVectorDBService()
    await db.create_collection(COLL, CollectionConfig(embedding_size=2))
    scroll = AsyncMock(wraps=db.scroll)
    searchable = AsyncMock()
    db.scroll = scroll  # type: ignore[method-assign]
    db.make_searchable = searchable  # type: ignore[method-assign]
    return db, scroll, searchable


async def test_a_first_index_lists_nothing_and_makes_the_store_searchable_once() -> None:
    db, scroll, searchable = await _world()
    mark_fresh_vrid(VRID)
    await index(make_store(db), Blob(), TEXT)
    assert len(db.collections[COLL]) == 3, "the points are written"
    assert scroll.await_count == 0
    searchable.assert_awaited_once_with(COLL)


async def test_an_index_of_a_virtual_record_id_this_run_did_not_mint_still_sweeps() -> None:
    db, scroll, searchable = await _world()
    mark_fresh_vrid(None)
    await index(make_store(db), Blob(), TEXT)
    assert scroll.await_count >= 1
    assert searchable.await_count >= 1


async def test_a_reconciliation_sweeps_even_when_the_id_is_marked_fresh(monkeypatch) -> None:
    db, scroll, _ = await _world()
    store, blob = make_store(db), Blob()
    calls: list[dict] = []
    real = store._sweep_stray_points

    async def spy(*args, **kwargs):  # noqa: ANN202
        calls.append(kwargs)
        return await real(*args, **kwargs)

    monkeypatch.setattr(store, "_sweep_stray_points", spy)
    mark_fresh_vrid(VRID)
    await index(store, blob, TEXT)
    assert calls == [{"first_index": True}] and scroll.await_count == 0
    calls.clear()
    await index(store, blob, "alpha\n\nbeta\n\ndelta")  # stored blocks exist: a reconciliation, never a first index
    assert calls and all("first_index" not in c for c in calls)
    assert scroll.await_count >= 1


async def test_a_failing_refresh_does_not_fail_the_first_index(caplog: pytest.LogCaptureFixture) -> None:
    db, scroll, searchable = await _world()
    searchable.side_effect = RuntimeError("store down sentinel-7f3a")
    mark_fresh_vrid(VRID)
    store = make_store(db)
    store.logger = logging.getLogger("test.stray_sweep_first_index")
    with caplog.at_level(logging.DEBUG, logger=store.logger.name):
        await index(store, Blob(), TEXT)
    assert len(db.collections[COLL]) == 3 and scroll.await_count == 0
    fields = failure_line(caplog.records, "stray_sweep.refresh_failed", "internal", logging.WARNING, "sentinel-7f3a")
    assert fields["virtual_record_id"] == VRID
