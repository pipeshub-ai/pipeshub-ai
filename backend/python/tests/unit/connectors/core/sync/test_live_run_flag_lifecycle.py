"""The catch-up a live run owes (``pendingResync``, recorded by ``owe_catch_up_on_live_run`` or by ``begin_licence``'s
LIVE_RUN branch) through the REAL ``run_sync_task`` / ``_finalize`` / ``_reissue_pending_resync``. The graph is a dict with a real
compare-and-set (``update_node_fields_if_match`` matches every expected field), so the product's CAS semantics are what decide.

What is attacked:
- the run's own start step clears ``pendingResync`` ("a resync asked for before this run began is served by it"). A debt recorded on the
  row AFTER the run's start write and BEFORE that clear (phase B of a peer, or a consumer's fence, landing during the run's declaration
  write) is wiped: the run began before that boot, so by the product's own rule it does not serve the catch-up, and nothing re-runs it;
- every finish path (success, error, user cancel, shutdown cancel, superseded) and whether the flag recorded mid-run is honoured;
- a debt recorded twice runs once (no loop).
"""
# ruff: noqa: ANN001, ANN202, ANN204, ANN401
from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.sync import resume_claim as rc
from app.connectors.core.sync import sync_runner as sr
from app.connectors.core.sync.sync_coordinator import SyncLease
from app.connectors.core.sync.sync_dispatcher import SubmitResult, SyncSpec

LOG = logging.getLogger("live_run_flag")
CID = "c1"


class DictGraph:
    """One app row; a CAS that compares every expected field (a missing field is None)."""

    def __init__(self, row: dict[str, Any]) -> None:
        self.row = dict(row)
        self.writes: list[tuple[str, dict]] = []

    async def get_document(self, document_key=None, collection=None, raise_on_error=False, **_k):
        return dict(self.row)

    async def batch_upsert_nodes(self, nodes, collection=None, **_k):
        for n in nodes:
            self.row.update({k: v for k, v in n.items() if k != "id"})
            self.writes.append(("upsert", dict(n)))
        return True

    async def update_node(self, key, collection, fields=None, **_k):
        self.row.update(fields)
        self.writes.append(("update", dict(fields)))
        return True

    async def update_node_fields_if_match(self, key, collection, fields, expected, **_k):
        if all(self.row.get(k) == v for k, v in expected.items()):
            self.row.update(fields)
            self.writes.append(("cas", dict(fields)))
            return True
        return False

    def __getattr__(self, name):  # kh_scope_*, notify hooks, history reads: harmless no-ops
        return AsyncMock(return_value=None)


class Disp:
    def __init__(self) -> None:
        self.submitted: list[Any] = []

    async def submit(self, spec):
        self.submitted.append(spec)
        return SubmitResult.ACCEPTED


async def _owe_now(g: DictGraph) -> bool:
    """A peer's phase B (``owe_catch_up_on_live_run`` on the row as it reads it now), or ``begin_licence`` meeting the live run."""
    return await rc.owe_catch_up_on_live_run(g, CID, await g.get_document(CID))


async def _run(g: DictGraph, *, owe_at: str, body=None, coordinator=None, lease=None, cancel_after: float | None = None):
    """``owe_at``: when the debt is recorded: 'declaration' (after the start write, during the run's declaration write, i.e. before the
    run's own start-step clear), 'body' (while the run body runs), 'twice' (two boots during the body), 'none'."""
    disp = Disp()
    owed: list[bool] = []

    async def declaration(connector, graph_provider=None):
        if owe_at == "declaration":
            owed.append(await _owe_now(g))
        return False

    async def run_sync():
        if owe_at in ("body", "twice"):
            owed.append(await _owe_now(g))
            if owe_at == "twice":
                owed.append(await _owe_now(g))
        if body is not None:
            await body()

    connector = MagicMock()
    connector.run_sync = AsyncMock(side_effect=run_sync)
    spec = SyncSpec(connector_id=CID, connector_name="s3", org_id="o")
    with patch.object(sr, "publish_connector_declaration", declaration), \
         patch("app.connectors.core.sync.sync_dispatcher.get_dispatcher", lambda: disp), \
         patch.object(sr, "drain_queued_syncs", AsyncMock(return_value=[])):
        task = asyncio.ensure_future(sr.run_sync_task(connector, CID, g, LOG, lease=lease, coordinator=coordinator, resync_spec=spec))
        if cancel_after is not None:
            await asyncio.sleep(cancel_after)
            task.cancel()
        with __import__("contextlib").suppress(BaseException):
            await task
        await sr.join_cleanup_tasks(5)
        for _ in range(20):
            await asyncio.sleep(0)
    return owed, disp.submitted


def _row() -> dict:
    return {"id": CID, "status": "IDLE", "lastSyncStartedAtTimestamp": 1, "updatedAtTimestamp": 1, "pendingResync": False}


@pytest.mark.asyncio
async def test_a_debt_recorded_during_the_runs_declaration_write_survives_to_its_finish() -> None:
    """The row shows the run (SYNCING, its start) from the start write on; a peer that reads it then records the debt (CAS on that
    run). The run's start-step clear then reads the flag and wipes it. Expected: the finish re-issues once. """
    g = DictGraph(_row())
    owed, submitted = await _run(g, owe_at="declaration")
    print(f"FLAG declaration owed={owed} submitted={len(submitted)} pendingResync={g.row.get('pendingResync')} writes={g.writes}")
    assert owed == [True], owed
    assert len(submitted) == 1 or g.row.get("pendingResync"), "the debt recorded on the live run was wiped by the run's start step: catch-up lost"


@pytest.mark.parametrize("ending", ["success", "error"])
@pytest.mark.asyncio
async def test_a_debt_recorded_during_the_body_is_re_issued_once_at_the_finish(ending) -> None:
    async def body():
        if ending == "error":
            raise RuntimeError("source failed")

    g = DictGraph(_row())
    owed, submitted = await _run(g, owe_at="body", body=body)
    print(f"FLAG body ending={ending} owed={owed} submitted={len(submitted)} pendingResync={g.row.get('pendingResync')}")
    assert owed == [True] and len(submitted) == 1 and g.row.get("pendingResync") is False


@pytest.mark.asyncio
async def test_a_debt_recorded_twice_runs_once() -> None:
    g = DictGraph(_row())
    owed, submitted = await _run(g, owe_at="twice")
    assert owed == [True, True] and len(submitted) == 1, (owed, len(submitted))


@pytest.mark.parametrize("how", ["user_cancel", "shutdown"])
@pytest.mark.asyncio
async def test_a_debt_recorded_before_a_cancel_is_kept_for_the_next_run_or_boot(how) -> None:
    """A cancel (``/sync/stop`` clears the flags before it cancels; here only the cancel is modelled) and a shutdown cancel (no re-issue
    during shutdown: the flag must stay on the row for the next boot)."""
    async def body():
        await asyncio.sleep(30)

    coordinator = MagicMock()
    coordinator.end = AsyncMock()
    coordinator.shutting_down = how == "shutdown"
    lease = SyncLease(connector_id=CID, token="t", acquired_at_ms=0)
    g = DictGraph(_row())
    owed, submitted = await _run(g, owe_at="body", body=body, coordinator=coordinator, lease=lease, cancel_after=0.5)
    print(f"FLAG cancel how={how} owed={owed} submitted={len(submitted)} pendingResync={g.row.get('pendingResync')} status={g.row.get('status')}")
    assert owed == [True]
    if how == "shutdown":
        assert not submitted and g.row.get("pendingResync") is True, "a shutdown must leave the debt on the row for the next boot"
    else:
        assert len(submitted) == 1 or g.row.get("pendingResync") is True


@pytest.mark.asyncio
async def test_a_superseded_run_still_hands_the_debt_back() -> None:
    """The run loses its lease (another owner): its finalizer writes no status, and the debt recorded on its row is still handed back."""
    coordinator = MagicMock()
    coordinator.end = AsyncMock()
    coordinator.shutting_down = False
    lease = SyncLease(connector_id=CID, token="t", acquired_at_ms=0)
    g = DictGraph(_row())

    async def body():
        lease.lost.set()
        await asyncio.sleep(0)

    owed, submitted = await _run(g, owe_at="body", body=body, coordinator=coordinator, lease=lease)
    print(f"FLAG superseded owed={owed} submitted={len(submitted)} pendingResync={g.row.get('pendingResync')} status={g.row.get('status')}")
    assert owed == [True]
    assert g.row.get("status") == "SYNCING", "a run that lost its lease must not write the status"
    assert len(submitted) == 1 or g.row.get("pendingResync") is True
