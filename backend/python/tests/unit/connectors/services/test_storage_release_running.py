"""A release storage is still busy with: it answers 202 while it goes on deleting a large connector's files."""

from __future__ import annotations

import logging
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.data_processor import storage_cleanup
from app.connectors.core.base.data_processor.storage_cleanup import StorageReleaseResult
from app.connectors.services import storage_release
from app.connectors.services.delete_notices import STUCK_AT_ATTEMPTS
from app.connectors.services.late_write_sweep import (
    list_pending_late_write_sweeps,
    record_pending_late_write_sweep,
    release_late_storage,
)
from app.connectors.services.storage_release import (
    list_pending_storage_releases,
    record_pending_storage_release,
    release_connector_storage,
)

from . import test_late_write_sweep as late
from .test_storage_release_finisher import KB, ORG, Config

NOW = 10 * 24 * 60 * 60 * 1000


@pytest.fixture(autouse=True)
def _other_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage_release, "delete_connector_schemas", AsyncMock(return_value=True))
    monkeypatch.setattr(storage_release, "retire_connector_epoch", AsyncMock(return_value=True))


async def _release(config: Config, notices: AsyncMock, *, now: int = NOW, **result: bool) -> bool | None:
    helper = SimpleNamespace(release_connector_storage=AsyncMock(return_value=StorageReleaseResult(**result)))
    return await release_connector_storage(
        MagicMock(), helper, config, org_id=ORG, connector_id=KB, now_ms=lambda: now, notices=notices,
    )


async def _recorded() -> Config:
    config = Config()
    await record_pending_storage_release(config, org_id=ORG, connector_id=KB, now_ms=NOW)
    return config


async def test_it_is_no_failed_attempt_and_nobody_is_told_it_takes_long() -> None:
    config, notices = await _recorded(), AsyncMock()
    for call in range(STUCK_AT_ATTEMPTS + 1):
        assert await _release(config, notices, now=NOW + call, running=True) is None
        (intent,) = await list_pending_storage_releases(config)
        assert (intent["attempts"], intent["nextAttemptAt"]) == (0, NOW + call)  # due at the loop's next tick
    notices.rescheduled.assert_not_awaited()
    notices.removed.assert_not_awaited()

    assert await _release(config, notices, completed=True) is True
    assert await list_pending_storage_releases(config) == []
    notices.removed.assert_awaited_once()


async def test_what_fails_beside_it_still_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    config, notices = await _recorded(), AsyncMock()
    monkeypatch.setattr(storage_release, "retire_connector_epoch", AsyncMock(return_value=False))
    assert await _release(config, notices, running=True) is False
    (intent,) = await list_pending_storage_releases(config)
    assert intent["attempts"] == 1 and intent["nextAttemptAt"] > NOW
    notices.rescheduled.assert_awaited_once()


async def test_a_late_pass_that_finds_it_has_not_failed_and_the_next_one_looks_again(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Files that indexing stored after the delete's own release. The watch over the connector ends only once they are gone."""
    helper = SimpleNamespace(release_connector_storage=AsyncMock(return_value=StorageReleaseResult(running=True)), close=AsyncMock())
    monkeypatch.setattr(storage_cleanup, "StorageCleanupHelper", lambda *_a: helper)
    config, graph, logger = Config(), late.Graph(passes=[(0, 0)]), logging.getLogger("late")
    await record_pending_late_write_sweep(
        config, late.Graph(), org_id=late.ORG, connector_id=late.CONNECTOR, now_ms=late.NOW - 2 * late.QUIET_MS,
    )
    sweeper = late.sweeper(graph, config)
    sweeper.logger, sweeper.release_storage = logger, partial(release_late_storage, logger, graph, config)
    with caplog.at_level(logging.INFO, logger="late"):
        assert await sweeper.tick() == {"swept": 1}
    assert [r for r in caplog.records if r.exc_info] == []
    (watch,) = await list_pending_late_write_sweeps(config)
    assert watch["nextAttemptAt"] > late.NOW
