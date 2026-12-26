"""A sampled comparison (``kg.net.maybe_compare``) whose walk runs past its statement limit pauses that comparison; a timeout of kg's own read, a pool timeout or a lock
timeout does not."""
from __future__ import annotations

import logging

import pytest

from app.core.db.errors import DbTimeout, LockTimeout, PoolTimeout
from app.services.graph_db.postgres.kg import net
from tests.support.log_capture import failure_line

DRIVER_TEXT = "canceling statement due to statement timeout"


@pytest.fixture(autouse=True)
def _every_read_sampled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(net.SAMPLE_ENV, "1")
    monkeypatch.setattr(net, "_SLOW", {})


def _walk_past_limit() -> Exception:
    try:
        raise net.WalkPastLimit from DbTimeout(DRIVER_TEXT)
    except net.WalkPastLimit as e:
        return e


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
        assert await _tries(_walk_past_limit()) == 1
    failure_line(caplog.records, "graph.provider.step_failed", "timeout", logging.WARNING, DRIVER_TEXT)


@pytest.mark.parametrize("error", [DbTimeout(DRIVER_TEXT), PoolTimeout("no pooled connection became free in time"), LockTimeout("canceling statement due to lock timeout")],
                         ids=["kg_read_timeout", "pool_timeout", "lock_timeout"])
async def test_other_timeouts_do_not_pause_the_comparison(error: Exception) -> None:
    """A plain DbTimeout here is kg's own read in the sample (the walk's is raised as WalkPastLimit): the next sampled read compares again."""
    assert await _tries(error) == 2
