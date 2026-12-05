# pyright: ignore-file

"""
Box on the simulator – throttling, errors, expired tokens and big folders
=========================================================================

The simulator answers injected faults in Box's error body (a 429 with Retry-After). Each test makes Box misbehave
during a sync and checks that the sync still ends with PipesHub matching Box, and that no one gains or loses access
because of it (sim_world.py). A fault that never fired fails the test: it would prove nothing.

  TC-BOXSIM-EDGE-001  429s with Retry-After on folder listings during a first sync lose nothing
  TC-BOXSIM-EDGE-002  Transient 503s on collaborator lists during a first sync grant and revoke nothing wrongly
  TC-BOXSIM-EDGE-003  Every access token expires between syncs: the next one signs in again
  TC-BOXSIM-EDGE-004  The user list fails during an incremental sync: no one gains or loses access
  TC-BOXSIM-EDGE-005  A folder of more than one listing page (1,000 items a page)
"""

import pytest
from connectors.box.box_sim_access_test import is_external_denial
from connectors.box.sim_instances import base_enterprise, small_enterprise
from connectors.box.sim_world import BoxWorld, fault, succeeded


@pytest.mark.integration
@pytest.mark.box_sim
@pytest.mark.asyncio(loop_scope="session")
class TestBoxSimFailures:

    async def test_tc_boxsim_edge_001_rate_limited_listings(self, box_world: BoxWorld) -> None:
        w = box_world
        await w.start(base_enterprise(), enable=False)
        w.sim.set_faults(fault(r"^/2\.0/folders/[0-9]+/items$", 429, every_nth=3, max_times=12))
        assert succeeded(await w.enable())
        assert w.sim.faults_fired(), "no 429 was served"
        w.sim.clear_faults()
        await w.assert_matches_source("after a first sync with 429s on folder listings", allow=is_external_denial)

    async def test_tc_boxsim_edge_002_transient_errors_on_collaborators(self, box_world: BoxWorld) -> None:
        w = box_world
        await w.start(base_enterprise(), enable=False)
        w.sim.set_faults(fault(r"^/2\.0/(folders|files)/[0-9]+/collaborations$", 503, every_nth=4, max_times=6))
        await w.enable()
        assert w.sim.faults_fired(), "no 503 was served"
        w.sim.clear_faults()
        # A run that could not read every collaborator list may end partial; the next one finishes the job.
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a first sync with 503s on collaborator lists, and one more sync",
                                      allow=is_external_denial)

    async def test_tc_boxsim_edge_003_expired_tokens(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        assert w.sim.call("POST", "/_sim/box/tokens/expire")["expired"] > 0, "no token was issued to expire"
        w.ops({"op": "add_file", "key": "after_expiry", "parent": "docs", "name": "after expiry.txt"})
        assert succeeded(await w.sync())
        assert await w.record_of("after_expiry") is not None, "nothing was read after the tokens expired"
        await w.assert_matches_source("after the tokens expired", allow=is_external_denial)

    async def test_tc_boxsim_edge_004_user_list_fails(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        w.ops({"op": "collaborate", "key": "c-admin-ned", "item": "admin", "who": "user:ned", "role": "viewer"})
        w.sim.set_faults(fault(r"^/2\.0/users$", 503))
        await w.sync()
        assert w.sim.faults_fired(), "the user list was never asked for"
        w.sim.clear_faults()
        # Ned's new grant may wait for a run with the user list; nothing else may change.
        await w.assert_matches_source(
            "after an incremental sync without the user list", allow=lambda p: is_external_denial(p) or (
                p["type"] in ("DENIED", "MISSING") and (p.get("user", "").startswith("boxit-ned@") or
                                                      p.get("item") in ("Admin", "audit.docx"))))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the next sync", allow=is_external_denial)

    async def test_tc_boxsim_edge_005_folder_of_more_than_one_page(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(small_enterprise(files=1010)))
        assert len(await w.records()) == 1011, "a folder of 1,010 files did not arrive whole"
        await w.assert_matches_source("after a first sync of a folder of 1,010 files")
