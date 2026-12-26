"""The start-up sweep and the lease read against OSS's own coordinator."""
# ruff: noqa: ANN202
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import pytest

from app.connectors.core.sync import resume_claim as rc
from app.connectors.core.sync.sync_coordinator import LocalSyncCoordinator

LOG = logging.getLogger("sweep_and_lease_read")


def _graph(stuck=()):
    gp = AsyncMock()

    async def _by_field(collection, field, values, fields):
        if field == "status":
            return [{"id": c, "orgId": "o1", "status": "SYNCING"} for c in stuck]
        return []

    gp.get_nodes_by_field_in = AsyncMock(side_effect=_by_field)
    gp.batch_upsert_nodes = AsyncMock()
    gp.get_all_orgs = AsyncMock(return_value=[{"_key": "o1"}])
    return gp


async def _sweep(graph, coordinator):
    from app.connectors_main import reset_stale_sync_state

    with patch("app.connectors_main.get_coordinator", return_value=coordinator), patch(
        "app.connectors_main.max_connector_workers", return_value=1
    ), patch("app.connectors_main.sync_executor_enabled", return_value=False):
        await reset_stale_sync_state(graph, LOG)


def _written(graph):
    return [n for call in graph.batch_upsert_nodes.await_args_list for n in call.args[0]]


async def test_the_sweep_does_not_reset_a_run_that_is_alive_in_this_process_while_it_waited_for_the_store() -> None:
    """A single-replica install: the claim store opens late, the sweep is deferred behind it, and the drain has started a run in
    this process meanwhile. OSS's coordinator reports no liveness, so the sweep cannot read the lease through ``peek_many``; the run
    holds its lease in this process, and that is what it must leave alone."""
    coordinator = LocalSyncCoordinator(LOG)
    assert coordinator.reports_liveness is False
    await coordinator.begin("c-live")  # the drain's (or a user's, or a schedule's) run holds its lease here
    graph = _graph(stuck=["c-live", "c-dead"])
    await _sweep(graph, coordinator)
    assert [n["id"] for n in _written(graph)] == ["c-dead"], "only the row no run of this process is alive on is reset"


async def test_a_lease_read_of_oss_coordinator_is_unknown_not_dead() -> None:
    """``LocalSyncCoordinator.peek_many`` answers "nothing is live", which is not the same as nothing being live: the lease read is
    unknown, and the heartbeat decides."""
    from app.connectors_main import _lease_held

    with patch("app.connectors_main.get_coordinator", return_value=LocalSyncCoordinator(LOG)):
        assert await _lease_held("c1", LOG) is None


@pytest.fixture(autouse=True)
def _clean():
    rc.reset_pod_clock_state()
    yield
    rc.reset_pod_clock_state()
