# pyright: ignore-file

"""
OneDrive on the Microsoft Graph simulator: failures Microsoft really answers
===========================================================================

  TC-ODSIM-FAIL-001  Transient 503s and 429s on drive deltas and the user listing: the sync retries, ends well, and
                     everyone sees what Microsoft lets them open
  TC-ODSIM-FAIL-002  One person's drive answers 500 throughout a full resync: the run removes none of that drive's
                     records; the next sync restores the match
"""

import re

import pytest

from connectors.onedrive.graph_sim_world import (
    GraphWorld,
    fault,
    onedrive_known,
    succeeded,
)


@pytest.mark.integration
@pytest.mark.onedrive_sim
@pytest.mark.asyncio(loop_scope="session")
class TestOneDriveSimFailures:

    async def test_tc_odsim_fail_001_transient_errors_recover(self, onedrive_sim_world: GraphWorld) -> None:
        w = onedrive_sim_world
        w.sim.set_faults(fault(r"^/v1\.0/.*/root/delta", 503, every_nth=4, max_times=6),
                         fault(r"^/v1\.0/+users$", 429, first_n=2))
        assert succeeded(await w.start())
        assert w.sim.faults_fired(), "no fault fired, so the test proved nothing"
        w.sim.clear_faults()
        await w.assert_matches_source("after a sync through transient errors", allow=onedrive_known(w))

    async def test_tc_odsim_fail_002_failing_drive_removes_nothing(self, onedrive_sim_world: GraphWorld) -> None:
        w = onedrive_sim_world
        assert succeeded(await w.start())
        owner = next(u for e, u in sorted(w.synced_people().items())
                     if u["active"] and len(w.sim.drive_items(u["oid"])) > 3)
        drive_items = set(w.sim.drive_items(owner["oid"]))
        before = {r["externalRecordId"] for r in await w.records()} & drive_items
        assert before, f"{owner['email']}'s drive has no records to keep"
        oid, drive = owner["oid"], re.escape(w.sim.graph(f"/v1.0/users/{owner['oid']}/drive").json()["id"])
        # The Graph SDK sends /v1.0//users/...: the fault sees the path as sent.
        w.sim.set_faults(fault(rf"^/v1\.0/+(users/{oid}/drive|drives/{drive}|_od/drives/(@user:{oid}|{drive}))(/.*)?$", 500))
        await w.sync(full=True)
        assert w.sim.faults_fired(), "no fault fired, so the test proved nothing"
        after = {r["externalRecordId"] for r in await w.records()}
        assert before <= after, f"a full resync that could not read a drive removed {len(before - after)} of its records"
        w.sim.clear_faults()
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the drive answers again", allow=onedrive_known(w))
