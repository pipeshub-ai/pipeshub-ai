# pyright: ignore-file

"""
Google Drive (Workspace) on the simulator: faults the connector must ride out
============================================================================

Each test injects a fault, syncs, checks the fault fired (a fault the connector never met proves nothing), and
compares every probed person with Google once a clean sync has run: nothing lost, nothing leaked.

  TC-GDSIM-FAIL-001  429 rateLimitExceeded on file listings during the first sync
  TC-GDSIM-FAIL-002  Transient 503s on permission reads during the first sync
  TC-GDSIM-FAIL-003  Paging that goes wrong: a repeated page token and short pages on file listings
  TC-GDSIM-FAIL-004  The token endpoint fails twice (an expired token that cannot be refreshed at once)
  TC-GDSIM-FAIL-005  The change feed answers 500 on an incremental sync; the next sync catches up
"""

import pytest

from connectors.google_drive_workspace.drive_sim_world import (
    DriveWorld,
    status_fault,
    succeeded,
    unreadable_discoverable_share,
)


async def _settles(w: DriveWorld, label: str) -> None:
    await w.assert_matches_source(label, allow=unreadable_discoverable_share(w))


@pytest.mark.integration
@pytest.mark.google_drive_workspace_sim
@pytest.mark.asyncio(loop_scope="session")
class TestGoogleDriveSimFailures:

    async def test_tc_gdsim_fail_001_rate_limited_listing(self, drive_world: DriveWorld) -> None:
        w = drive_world
        w.sim.faults(status_fault(r"/drive/v3/files$", 429, first_n=4))
        await w.start()
        assert w.sim.clear_faults(), "the 429s never fired"
        assert succeeded(await w.sync())
        await _settles(w, "after a first sync that met 429s")

    async def test_tc_gdsim_fail_002_transient_permission_errors(self, drive_world: DriveWorld) -> None:
        w = drive_world
        w.sim.faults(status_fault(r"/permissions$", 503, first_n=6))
        await w.start()
        assert w.sim.clear_faults(), "the 503s never fired"
        assert succeeded(await w.sync())
        await _settles(w, "after a first sync that met 503s on permissions")

    async def test_tc_gdsim_fail_003_paging_faults(self, drive_world: DriveWorld) -> None:
        w = drive_world
        w.sim.faults({"match": {"path_regex": r"/drive/v3/files$", "method": "GET"},
                      "effect": {"type": "page_token", "mode": "repeat"}, "trigger": {"first_n": 2}},
                     {"match": {"path_regex": r"/drive/v3/files$", "method": "GET"},
                      "effect": {"type": "page_token", "mode": "short"}, "trigger": {"every_nth": 3}})
        assert succeeded(await w.start())
        assert w.sim.clear_faults(), "the paging faults never fired"
        await _settles(w, "after a first sync with repeated and short pages")

    async def test_tc_gdsim_fail_004_token_endpoint_errors(self, drive_world: DriveWorld) -> None:
        w = drive_world
        w.sim.faults(status_fault(r"/token$", 500, method="POST", first_n=2))
        await w.start()
        assert w.sim.clear_faults(), "the token errors never fired"
        assert succeeded(await w.sync())
        await _settles(w, "after the token endpoint failed twice")

    async def test_tc_gdsim_fail_005_change_feed_error(self, drive_world: DriveWorld) -> None:
        w = drive_world
        assert succeeded(await w.start())
        w.sim.advance(counts={"rename": 3, "share_user": 3, "trash": 2})
        w.sim.faults(status_fault(r"/drive/v3/changes$", 500, first_n=3))
        await w.sync()
        assert w.sim.clear_faults(), "the change feed errors never fired"
        assert succeeded(await w.sync())
        await _settles(w, "after an incremental sync that met 500s, and one that did not")
