"""A sampled comparison (``kg.net.maybe_compare``) whose walk runs past its statement limit pauses that comparison; a pool or lock timeout does not."""
from __future__ import annotations

import logging

import pytest

from app.core.db.errors import DbTimeout, LockTimeout, PoolTimeout
from app.services.graph_db.postgres.kg import net


@pytest.fixture(autouse=True)
def _every_read_sampled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(net.SAMPLE_ENV, "1")
    monkeypatch.setattr(net, "_SLOW", {})


async def _tries(error: Exception, times: int = 2) -> int:
    ran = 0

    async def run(_differs: object) -> bool:
        nonlocal ran
        ran += 1
        raise error
    for _ in range(times):
        net.maybe_compare(run, None, "org-1", ["app-1"], "hierarchy_trash", lambda _tx: None)  # type: ignore[arg-type]
        await net.settle()
    return ran


async def test_a_walk_past_its_limit_pauses_the_comparison_and_says_so(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger=net.logger.name):
        assert await _tries(DbTimeout("canceling statement due to statement timeout")) == 1
    assert [r.getMessage() for r in caplog.records].count("graph.provider.step_failed") == 1
    assert "statement timeout" not in caplog.text


@pytest.mark.parametrize("error", [PoolTimeout("no pooled connection became free in time"), LockTimeout("canceling statement due to lock timeout")])
async def test_a_pool_or_lock_timeout_does_not_pause_the_comparison(error: Exception) -> None:
    assert await _tries(error) == 2
