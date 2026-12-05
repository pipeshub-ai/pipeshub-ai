# pyright: ignore-file

"""
Outlook on the Microsoft Graph simulator: failures Microsoft really answers
==========================================================================

  TC-OLSIM-FAIL-001  Transient 503s on message listings and 429s on the user listing: the sync retries, ends well, and
                     everyone sees their own mail
  TC-OLSIM-FAIL-002  Graph refuses every stored mail delta token (410 resyncRequired): the next sync reads the folders
                     again in full, nothing is lost or doubled
"""

import pytest

from connectors.onedrive.graph_sim_world import GraphWorld, fault, succeeded


@pytest.mark.integration
@pytest.mark.outlook_sim
@pytest.mark.asyncio(loop_scope="session")
class TestOutlookSimFailures:

    async def test_tc_olsim_fail_001_transient_errors_recover(self, outlook_sim_world: GraphWorld) -> None:
        w = outlook_sim_world
        w.sim.set_faults(fault(r"^/v1\.0/+users/[^/]+/mailFolders/[^/]+/messages", 503, every_nth=5, max_times=6),
                         fault(r"^/v1\.0/+users$", 429, first_n=2))
        assert succeeded(await w.start())
        assert w.sim.faults_fired(), "no fault fired, so the test proved nothing"
        w.sim.clear_faults()
        await w.assert_matches_source("after a sync through transient errors")

    async def test_tc_olsim_fail_002_expired_delta_tokens(self, outlook_sim_world: GraphWorld) -> None:
        w = outlook_sim_world
        assert succeeded(await w.start())
        changes = w.sim.advance(delta_expire=1, mail_new=2)
        assert succeeded(await w.sync())
        await w.assert_matches_source(f"after Graph expired every delta token {changes}")
