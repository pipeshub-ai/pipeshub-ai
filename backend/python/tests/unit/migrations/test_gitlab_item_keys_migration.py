"""The keys of GitLab issues and merge requests are brought in line when the service starts, also for connectors that do not sync."""

from __future__ import annotations

import inspect
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app import connectors_main
from app.connectors.sources.gitlab.item_keys import LAST_SYNC, last_sync
from app.core.org_context import current_org_id
from app.migrations import gitlab_item_keys_migration as migration
from tests.support.log_capture import assert_event_absent, failure_line

APPS = [
    {"_key": "off", "orgId": "org-1", "type": "GitLab", "isActive": False},
    {"_key": "on", "orgId": "org-2", "type": "GitLab", "isActive": True},
    {"_key": "own", "orgId": "org-1", "type": "GitLab Personal", "isActive": True},
    {"_key": "going", "orgId": "org-1", "type": "GitLab", "isActive": True, "status": "DELETING"},
    {"_key": "hub", "orgId": "org-1", "type": "GitHub Teams", "isActive": True},
    {"_key": "lost", "orgId": None, "type": "GitLab", "isActive": True},
]


@pytest.fixture
def service(monkeypatch) -> SimpleNamespace:
    seen = SimpleNamespace(points={}, done=[], processors=[], fails=set())

    class Point:
        def __init__(self, *, connector_id: str, org_id: str, **_: object) -> None:
            self.connector_id = connector_id

        async def read_sync_point(self, key: str) -> dict[str, Any]:
            return dict(seen.points.get((self.connector_id, key), {}))

    class Keys:
        def __init__(self, processor: Any, connector_id: str, sync_point: Point, logger: object) -> None:  # noqa: ANN401
            self.processor, self.connector_id, self.sync_point = processor, connector_id, sync_point

        async def bring_in_line(self) -> int:
            if self.connector_id in seen.fails:
                raise ConnectionError("store unavailable")
            assert self.connector_id == self.sync_point.connector_id
            seen.done.append((self.connector_id, self.processor.org_id, current_org_id()))
            return 0

    async def build(logger: object, data_store: object, config_service: object, org_id: str) -> SimpleNamespace:
        seen.processors.append(SimpleNamespace(org_id=org_id, cleanup=AsyncMock()))
        return seen.processors[-1]

    monkeypatch.setattr(migration, "SyncPoint", Point)
    monkeypatch.setattr(migration, "ItemKeys", Keys)
    monkeypatch.setattr(migration, "build_processor", build)
    monkeypatch.setattr(migration, "_list_apps", AsyncMock(return_value=APPS))
    return seen


class Lease:
    """The leader lease: another process holds it for the first ``taken`` tries."""

    def __init__(self, taken: int = 0) -> None:
        self.taken, self.tries, self.given_back = taken, 0, 0

    async def try_acquire(self) -> bool:
        self.tries += 1
        return self.tries > self.taken

    async def refresh(self) -> bool:
        return True

    async def release(self) -> None:
        self.given_back += 1

    async def close(self) -> None:
        pass


async def run(lock: Lease | None = None) -> bool:
    return await migration.run_gitlab_item_keys(object(), object(), object(), logging.getLogger("item-keys"), lock=lock or Lease())


async def test_every_gitlab_connector_is_brought_in_line_in_its_own_org_whether_it_is_on_or_off(service) -> None:
    assert await run() is True

    assert service.done == [("off", "org-1", "org-1"), ("on", "org-2", "org-2"), ("own", "org-1", "org-1")]
    assert all(p.cleanup.await_count == 1 for p in service.processors)


async def test_a_connector_in_line_costs_one_read(service) -> None:
    for connector_id in ("off", "on", "own"):
        service.points[(connector_id, LAST_SYNC)] = last_sync(1000)

    assert await run() is True

    assert service.done == [] and service.processors == []


async def test_one_that_fails_holds_up_no_other_and_is_reported(service, caplog) -> None:
    service.fails.add("off")

    assert await run() is False

    assert [c for c, *_ in service.done] == ["on", "own"]
    assert all(p.cleanup.await_count == 1 for p in service.processors)
    failure_line(caplog.records, "migration.gitlab_item_keys.failed", "unavailable", logging.WARNING, "store unavailable")


async def test_one_process_at_a_time_and_the_next_finds_it_done(service, monkeypatch) -> None:
    waits = []

    async def meanwhile(seconds: float) -> None:
        waits.append(seconds)
        for connector_id in ("off", "on", "own"):       # what the process with the lease did
            service.points[(connector_id, LAST_SYNC)] = last_sync(1000)

    monkeypatch.setattr(migration.asyncio, "sleep", meanwhile)

    assert await run(Lease(taken=1)) is True

    assert waits == [migration.LEASE_WAIT_SECONDS] and service.done == []


async def test_a_lease_that_never_comes_does_not_leave_it_undone(service, monkeypatch) -> None:
    """Redis is down, or the holder stopped: two at once would do no harm."""
    monkeypatch.setattr(migration.asyncio, "sleep", AsyncMock())
    lease = Lease(taken=10_000)

    assert await run(lease) is True

    assert lease.tries == migration.LEASE_TRIES and len(service.done) == 3


@pytest.mark.parametrize("broken", [False, True])
async def test_the_lease_is_given_back_and_nothing_is_raised_into_the_service(service, monkeypatch, caplog, broken) -> None:
    lease = Lease()
    monkeypatch.setattr(migration, "VectorMembershipBackfillLeaderLock", lambda *_a, **_k: lease)
    if broken:
        monkeypatch.setattr(migration, "_list_apps", AsyncMock(side_effect=ConnectionError("store unavailable")))

    await migration.run_gitlab_item_keys_at_startup(object(), object(), object(), logging.getLogger("item-keys"), redis_config=object())

    assert lease.given_back == 1 and bool(service.done) is not broken
    if broken:
        failure_line(caplog.records, "migration.gitlab_item_keys.failed", "unavailable", logging.WARNING, "store unavailable")
    else:
        assert_event_absent(caplog.records, "migration.gitlab_item_keys.failed")


def test_the_service_starts_it_beside_itself_and_stops_it_when_it_ends() -> None:
    source = inspect.getsource(connectors_main)
    assert "app.state.gitlab_item_keys_task = spawn_detached(\n                run_gitlab_item_keys_at_startup(" in source
    assert '"gitlab_item_keys_task",\n    ):' in source
