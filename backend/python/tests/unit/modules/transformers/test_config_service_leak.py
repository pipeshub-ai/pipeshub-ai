"""Why the tests of this package close the configuration services they build (``tests.support.config_services``).

A ``ConfigurationService`` starts a watch thread. A test that builds one and does not close it leaves the thread running
after the test ends, and the thread writes to the test's logger while the next test runs, where that test's log capture
counts the line as its own (an audit-middleware test saw 4 records where it expected 3).
"""
from __future__ import annotations

import asyncio
import logging
import threading

import pytest

from app.config.configuration_service import ConfigurationService
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from tests.support import config_services

log = logging.getLogger("leak-test")


class _ParksTheWatcher(InMemoryKeyValueStore):
    """A store whose change subscription blocks until released, so the watch thread's lifetime is up to the test."""

    def __init__(self) -> None:
        super().__init__(log)
        self.entered = threading.Event()
        self.release = threading.Event()

    async def subscribe_changes(self, *args: object, **kwargs: object) -> object:
        self.entered.set()
        await asyncio.to_thread(self.release.wait)  # parked: the watch thread cannot finish until the test lets it
        return None


@pytest.mark.asyncio
async def test_a_service_built_and_not_closed_leaves_its_watch_thread_running() -> None:
    # The leak, shown directly: with the store parking the subscription, the thread is alive once the service is built
    # and stays alive for as long as nothing closes the service.
    store = _ParksTheWatcher()
    service = ConfigurationService(log, store)
    try:
        assert store.entered.wait(10)
        assert service.watch_thread.is_alive()
        assert config_services.still_running([service])  # what the check reports for a test that ends here
    finally:
        store.release.set()
        await service.close()
    assert not service.watch_thread.is_alive()
    assert not config_services.still_running([service])


@pytest.mark.asyncio
async def test_the_fixture_records_a_service_built_in_the_test_and_closes_it() -> None:
    # Kills: a fixture that does not see the services a test builds (or does not close them). The autouse fixture is
    # active here: it recorded this service when it was built, and ``close_built`` ends its watch thread.
    store = _ParksTheWatcher()
    service = ConfigurationService(log, store)
    assert store.entered.wait(10) and service.watch_thread.is_alive()
    assert service in config_services._built
    store.release.set()
    await config_services.close_built()
    assert not service.watch_thread.is_alive()
    assert service not in config_services._built
