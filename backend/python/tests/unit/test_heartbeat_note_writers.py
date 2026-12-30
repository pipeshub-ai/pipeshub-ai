"""Who writes the heartbeat note (``syncHeartbeatSeen`` / ``syncHeartbeatSeenAt``) and the clock mark of a running status.

A pod-clock heartbeat is judged dead only by a note on the store's clock (``heartbeat_observed_dead``). The note is written by phase B of the
boot resume (a reader of a row), by the start-up sweep and by the stale repair; each is tested here against a graph that records the
compare-and-set it was asked for, so that a writer that stops noting is a test that fails."""
# ruff: noqa: ANN201, ANN202, ANN204
from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.sync import resume_claim as rc
from app.connectors.core.sync import sync_runner as sr

LOG = logging.getLogger("heartbeat_note_writers")
BEAT = 1_700_000_000_000


class Graph:
    def __init__(self, doc):
        self.doc = dict(doc)
        self.notes: list[dict] = []

    async def get_all_orgs(self, active=None):
        return [{"_key": "o1"}]

    async def get_nodes_by_field_in(self, collection, field, values, fields):
        if field == "status":
            return [dict(self.doc)] if self.doc.get("status") in values else []
        return []

    async def update_node_fields_if_match(self, cid, collection, updates, expected):
        if all(self.doc.get(k) == v for k, v in expected.items()):
            self.doc.update(updates)
            if rc.HB_SEEN_VALUE in updates:
                self.notes.append(dict(updates))
            return True
        return False

    async def batch_upsert_nodes(self, payloads, collection):
        return True


def _doc(**kw):
    return {"id": "c1", "orgId": "o1", "status": "SYNCING", "updatedAtTimestamp": BEAT, rc.HB_CLOCK: "pod",
            "lastSyncStartedAtTimestamp": BEAT - 1000, **kw}


def test_the_stale_repair_notes_a_pod_clock_heartbeat_it_cannot_yet_judge() -> None:
    import app.connectors_main as cm

    g = Graph(_doc())
    with patch("app.connectors_main.get_coordinator", return_value=None):
        asyncio.run(cm._repair_org_stale_syncs(g, LOG, "o1"))
    assert len(g.notes) == 1 and g.notes[0][rc.HB_SEEN_VALUE] == BEAT and g.notes[0][rc.HB_SEEN_AT] > 0
    assert g.doc["status"] == "SYNCING", "noted, not repaired: nothing has been seen not to move yet"


def test_the_start_up_sweep_notes_a_pod_clock_heartbeat_when_it_cannot_read_leases() -> None:
    """OSS with several replicas: the local coordinator reports no liveness, so the sweep judges by heartbeat, and a pod-clock one only by a note."""
    import app.connectors_main as cm

    g = Graph(_doc())
    coordinator = MagicMock()
    coordinator.reports_liveness = False
    coordinator.is_running_here = MagicMock(return_value=False)
    coordinator.peek_many = AsyncMock(return_value=set())
    with patch("app.connectors_main.get_coordinator", return_value=coordinator), patch("app.connectors_main.max_connector_workers", return_value=2), \
            patch("app.connectors_main.sync_executor_enabled", return_value=False):
        asyncio.run(cm.reset_stale_sync_state(g, LOG))
    assert len(g.notes) == 1 and g.notes[0][rc.HB_SEEN_VALUE] == BEAT
    assert g.doc["status"] == "SYNCING"


@pytest.mark.parametrize(("pending", "clock"), [(True, "pod"), (False, "store")])
def test_a_running_status_write_that_is_not_a_run_start_carries_the_clock_mark_of_its_writer(pending, clock) -> None:
    """A status write mid-run (a pending process writes SYNCING again, a retry) is a heartbeat: marked ``pod`` while its writer does not know
    the store's clock, else ``store`` (which also clears an older note)."""
    graph = MagicMock()
    graph.batch_upsert_nodes = AsyncMock(return_value=True)
    rc.reset_pod_clock_state()
    if pending:
        rc.expect_store()
    try:
        asyncio.run(sr.write_app_status(graph, LOG, "c1", "SYNCING"))
    finally:
        rc.reset_pod_clock_state()
    payload = graph.batch_upsert_nodes.await_args.args[0][0]
    assert payload[rc.HB_CLOCK] == clock
    assert (rc.HB_SEEN_VALUE in payload) is (clock == "store")


def test_an_idle_status_write_carries_no_heartbeat_mark() -> None:
    graph = MagicMock()
    graph.batch_upsert_nodes = AsyncMock(return_value=True)
    asyncio.run(sr.write_app_status(graph, LOG, "c1", "IDLE"))
    assert rc.HB_CLOCK not in graph.batch_upsert_nodes.await_args.args[0][0]
