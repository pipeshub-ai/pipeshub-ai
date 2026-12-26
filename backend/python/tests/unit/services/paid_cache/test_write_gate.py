"""Stored results are written unless ``PAID_CACHE_WRITE`` is off.

A record that a consumer from before the cache (1.1.0) deletes purges nothing, so a result written for it by a new pod would
stay for ever. With writes off a new pod stores no object, no manifest and takes no lock: nothing to orphan.
"""
from __future__ import annotations

import contextlib
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.indexing_exceptions import RecordDeletedError
from app.services.paid_cache import access
from app.services.paid_cache.cache import PaidResultCache, writes_enabled
from app.services.paid_cache.keys import CacheKey
from app.services.paid_cache.locks import InProcessLocks
from app.services.paid_cache.run import begin_run, clear_run
from app.utils.error_class import classify_error
from app.utils.logger import log_record_fields
from tests.support.log_capture import logged_line
from tests.support.paid_cache import MemoryResultStore, record_in_flight

ORG, REC = "org-1", "rec-1"


def _key(n: int = 0) -> CacheKey:
    return CacheKey(ORG, REC, "ocr_page", 1, "m", "p", "q", f"page{n}")


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> tuple[MemoryResultStore, InProcessLocks, PaidResultCache]:
    store, locks = MemoryResultStore(), InProcessLocks()
    cache = PaidResultCache(store, locks)
    monkeypatch.setattr(access, "paid_cache_for", lambda *_a, **_k: cache)
    yield store, locks, cache
    clear_run()


@pytest.mark.parametrize(("redis_mode", "default"), [("standalone", True), ("cluster", True), ("postgres", False), ("inprocess", False)])
def test_writes_are_on_unless_switched_off_or_without_a_redis_server(
    monkeypatch: pytest.MonkeyPatch, redis_mode: str, default: bool,
) -> None:
    """Without a Redis server the delete marker stays in one process, so nothing is stored unless the operator says so."""
    monkeypatch.setenv("REDIS_MODE", redis_mode)
    monkeypatch.delenv("PAID_CACHE_WRITE", raising=False)
    assert writes_enabled() is default
    for unclear in ("", " ", "junk"):                      # Compose passes an empty value for a variable that is not set
        monkeypatch.setenv("PAID_CACHE_WRITE", unclear)
        assert writes_enabled() is default
    for on in ("true", "1", "yes", "ON"):
        monkeypatch.setenv("PAID_CACHE_WRITE", on)
        assert writes_enabled() is True
    for off in ("false", "0", "no", " OFF "):
        monkeypatch.setenv("PAID_CACHE_WRITE", off)
        assert writes_enabled() is False


async def test_with_writes_off_every_call_is_made_and_nothing_is_stored(
    world: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
) -> None:
    store, locks, cache = world
    monkeypatch.setenv("PAID_CACHE_WRITE", "off")
    paid = AsyncMock(return_value="text")

    with record_in_flight(ORG, REC):
        scope = begin_run(ORG, REC, "rev1", "parse")
        for _ in range(2):
            assert await cache.get_or_compute(_key(), paid) == "text"
        await access.complete_run(scope, MagicMock(), sweep=True)
        await access.abandon_run(scope, MagicMock())

    assert paid.await_count == 2                      # as before the cache existed
    assert store.files == {}                          # no result, no manifest
    assert locks._held == {}                          # no lock taken


async def test_with_writes_off_a_result_that_is_already_stored_is_still_read(
    world: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
) -> None:
    store, _locks, cache = world
    with record_in_flight(ORG, REC):
        await cache.get_or_compute(_key(), AsyncMock(return_value="stored while writes were on"))
    monkeypatch.setenv("PAID_CACHE_WRITE", "off")
    paid = AsyncMock(return_value="paid again")

    with record_in_flight(ORG, REC):
        assert await cache.get_or_compute(_key(), paid) == "stored while writes were on"
        begin_run(ORG, REC, "rev2", "parse", refresh=True)
        assert await cache.get_or_compute(_key(), paid) == "paid again"      # a refresh bypasses the read

    assert paid.await_count == 1


async def test_with_writes_on_results_and_manifests_are_stored_and_purged(world: Any) -> None:  # noqa: ANN401
    store, _locks, cache = world
    paid = AsyncMock(return_value="text")
    with record_in_flight(ORG, REC):
        scope = begin_run(ORG, REC, "rev1", "parse")
        assert await cache.get_or_compute(_key(), paid) == "text"
        assert await cache.get_or_compute(_key(), paid) == "text"
        await access.complete_run(scope, MagicMock())
    assert paid.await_count == 1 and store.results(ORG, REC) and "manifests/rev1/parse.json" in store.paths(ORG, REC)

    await cache.purge_record(ORG, REC)
    assert store.paths(ORG, REC) == []


async def test_with_writes_off_a_record_deleted_by_a_consumer_from_before_the_cache_leaves_no_orphan(
    world: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
) -> None:
    """Mixed rollout: a new pod runs the record's paid stage while the delete is handled by an old consumer, which
    purges nothing. With writes off there is nothing to leave behind."""
    store, _locks, cache = world
    monkeypatch.setenv("PAID_CACHE_WRITE", "off")
    with record_in_flight(ORG, REC):
        scope = begin_run(ORG, REC, "rev1", "parse")
        for n in range(5):
            await cache.get_or_compute(_key(n), AsyncMock(return_value="text"))
        await access.complete_run(scope, MagicMock(), sweep=True)

    def old_consumer_deletes_the_record() -> None:
        return None                                    # a release from before the cache has no paid-result purge

    old_consumer_deletes_the_record()
    assert store.paths(ORG, REC) == []                 # 0 orphaned objects


async def test_a_parse_still_running_for_a_record_deleted_with_its_connector_stores_nothing(world: Any) -> None:  # noqa: ANN401
    """The parsing service cannot read the graph: the marker is what tells it."""
    store, locks, cache = world
    other_service = PaidResultCache(store, locks)
    with record_in_flight(ORG, REC):
        await cache.get_or_compute(_key(0), AsyncMock(return_value="stored"))
        assert store.results(ORG, REC)

        assert await cache.delete_records(ORG, [REC, "rec-2"]) == {REC: None, "rec-2": None}
        with contextlib.suppress(RecordDeletedError):
            await other_service.get_or_compute(_key(1), AsyncMock(return_value="late"))

    assert store.paths(ORG, REC) == []


class _Down(InProcessLocks):
    async def mark(self, name: str, ttl_ms: int, value: str = "1") -> None:
        raise ConnectionError("down")


class _StandIn(InProcessLocks):
    degraded = True


@pytest.mark.parametrize("locks", [_Down, _StandIn])
async def test_the_purge_goes_on_without_shared_delete_markers_and_its_ids_are_not_done(
    caplog: pytest.LogCaptureFixture, locks: type[InProcessLocks],
) -> None:
    """Redis is down (or its stand-in serves): a parse still running may store again, so the caller must repeat the ids."""
    store = MemoryResultStore()
    with record_in_flight(ORG, REC):
        await PaidResultCache(store, InProcessLocks()).get_or_compute(_key(), AsyncMock(return_value="stored"))
    outcomes = await PaidResultCache(store, locks()).delete_records(ORG, [REC])
    assert isinstance(outcomes[REC], ConnectionError)
    assert store.paths(ORG, REC) == []
    line = logged_line(caplog.records, logging.WARNING, "paid_cache.delete_markers_not_set")
    fields = log_record_fields(line)
    assert (fields["outcome"], fields["error_class"], fields["records"]) == ("failure", classify_error(ConnectionError("down")), 1)
