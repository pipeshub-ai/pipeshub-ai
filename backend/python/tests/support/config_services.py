"""Configuration services a test builds, closed when the test ends.

A ``ConfigurationService`` starts a watch thread that logs on its own schedule. Left running after the test that built it,
it writes to its logger during whichever test runs next, where that test's log capture counts the line as its own. The
autouse fixture records every service built while a test runs and closes it afterwards, so no test of a package that
applies it has to remember to, and it fails the test if a service or a detached debt write of the precision guard is
still running once that is done.
"""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from app.config.configuration_service import ConfigurationService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

DETACHED_WRITE = "unconfirmed-write-debt"
SETTLE_TIMEOUT = 10.0  # seconds; below the unit tests' per-test timeout, so a stalled write is reported, not waited out
_built: list[ConfigurationService] = []


async def settle_detached_writes() -> None:
    """Wait for the guard's detached debt writes that the current loop still has running."""
    pending = [t for t in asyncio.all_tasks() if t.get_name() == DETACHED_WRITE and not t.done()]
    if pending:
        # Bounded, and the writes are not cancelled: one that does not finish stays pending, and ``still_running``
        # reports it, so a stalled write fails the leak check instead of holding the teardown until the test times out.
        done, _ = await asyncio.wait(pending, timeout=SETTLE_TIMEOUT)
        for task in done:
            if not task.cancelled():
                task.exception()  # retrieved: a failed write is not an unretrieved exception


async def close_built() -> None:
    """Close every service built since the last call."""
    services, _built[:] = list(_built), []
    for service in services:
        await service.close()


def still_running(services: list[ConfigurationService]) -> list[str]:
    """The watch threads of *services* that are alive, and the detached debt writes still pending."""
    left = [f"the watch thread of a ConfigurationService (id {id(s)})" for s in services if _watcher_alive(s)]
    current = asyncio.current_task()
    return left + [t.get_name() for t in asyncio.all_tasks() if t is not current and t.get_name() == DETACHED_WRITE]


def _watcher_alive(service: ConfigurationService) -> bool:
    watcher = getattr(service, "watch_thread", None)
    return watcher is not None and watcher.is_alive()


@pytest.fixture(autouse=True)
async def nothing_of_the_test_keeps_running(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """Import into a package's conftest to apply it to every test there."""
    real_init = ConfigurationService.__init__

    def recording_init(self: ConfigurationService, *args: object, **kwargs: object) -> None:
        real_init(self, *args, **kwargs)
        _built.append(self)

    monkeypatch.setattr(ConfigurationService, "__init__", recording_init)
    yield
    built = list(_built)
    try:
        await settle_detached_writes()
    finally:
        await close_built()  # whatever the wait did, the services this test built are closed
    left = still_running(built)
    assert not left, f"a test left something running behind it: {left}"
