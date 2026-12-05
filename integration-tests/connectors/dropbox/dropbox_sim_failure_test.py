# pyright: ignore-file

"""
Dropbox on the simulator – edge cases and faults
================================================

The simulator's harness scenarios (connectors-simulator harness/dropbox/scenarios.py) on the stack: paging on every
list, 429s with Retry-After, transient 5xx, expired tokens, and a personal Dropbox. After each, every person opens
exactly what the oracle allows (sim_world.py).

  TC-DBXSIM-EDGE-001  Every list pages (files, members, groups, group members, team folders, shared folders, folder and
                      file members), through a first sync and list_folder/continue
  TC-DBXSIM-EDGE-002  429s with Retry-After on folder listings during the first sync
  TC-DBXSIM-EDGE-003  Transient 503s on shared folder member lists; the next sync finishes the job
  TC-DBXSIM-EDGE-004  Every access token expires between syncs: the connector refreshes and carries on
  TC-DBXSIM-EDGE-005  The activity log fails during an incremental sync: only the changes it announces wait, and the
                      next sync is right
  TC-DBXSIM-PER-001   The personal connector: its creator opens what the connected account reads, nobody else does
"""

import pytest
from connectors.dropbox.sim_instances import base_team, personal_account
from connectors.dropbox.sim_world import (
    ADMIN,
    DropboxWorld,
    fault,
    long_case,
    succeeded,
)

SMALL_PAGES = {"list_folder_page_size": 2, "members_page_size": 1, "groups_page_size": 1,
               "group_members_page_size": 1, "team_folders_page_size": 1, "shared_folders_page_size": 1,
               "folder_members_page_size": 1, "file_members_page_size": 1}


@pytest.mark.integration
@pytest.mark.dropbox_sim
@pytest.mark.asyncio(loop_scope="session")
class TestDropboxSimEdges:

    async def test_tc_dbxsim_edge_001_every_list_pages(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team(), behaviours=SMALL_PAGES))
        await w.assert_matches_source("after a first sync with pages of one or two")
        w.ops(*[{"op": "add_file", "key": f"page{i}", "in": "projects", "name": f"page {i}.txt"} for i in range(7)],
              {"op": "delete", "item": "guide"}, {"op": "rename", "item": "logo", "name": "logo-2.png"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after an incremental sync through paged list_folder/continue")

    @long_case
    async def test_tc_dbxsim_edge_002_rate_limited_listings(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        await w.start(base_team(), enable=False)
        w.sim.set_faults(fault(r"^files/list_folder", rate_limit=1, times=4, after=1))
        outcome = await w.enable()
        assert w.sim.faults_fired(), "no 429 was served"
        w.sim.clear_faults()
        assert succeeded(outcome), f"429s with Retry-After should be waited out, not fail the sync: {outcome}"
        await w.assert_matches_source("after a first sync with 429s on folder listings")

    @long_case
    async def test_tc_dbxsim_edge_003_transient_errors_on_folder_members(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        await w.start(base_team(), enable=False)
        w.sim.set_faults(fault(r"^sharing/list_folder_members", status=503, times=3))
        await w.enable()
        assert w.sim.faults_fired(), "no 503 was served"
        w.sim.clear_faults()
        # A run that could not read every member list may end failed; the next one finishes the job.
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a first sync with 503s on folder member lists, and one more sync")

    @long_case
    async def test_tc_dbxsim_edge_004_expired_tokens(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team()))
        assert w.sim.call("POST", "/_sim/dropbox/tokens/expire")["expired"] > 0, "no token was issued to expire"
        w.ops({"op": "add_file", "key": "after-expiry", "in": "projects", "name": "after expiry.txt"})
        assert succeeded(await w.sync())
        assert await w.record_of("after-expiry") is not None, "nothing was read after the tokens expired"
        await w.assert_matches_source("after the tokens expired")

    @long_case
    async def test_tc_dbxsim_edge_005_activity_log_fails(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team()))
        w.ops({"op": "folder_add_member", "folder": "carols", "principal": "user:ned", "access": "viewer"},
              {"op": "group_remove_member", "group": "eng", "member": "carol"})
        w.sim.set_faults(fault(r"^team_log/get_events", status=503))
        await w.sync()
        w.sim.clear_faults()
        # Sharing and group changes reach the connector through the log, so ned's new seat and carol's lost group may
        # wait for the run that reads it; nobody else may gain or lose anything.
        await w.assert_matches_source(
            "after an incremental sync without the activity log",
            allow=lambda p: (p["type"] in ("DENIED", "MISSING") and p.get("user", "").startswith("dbxit-ned@"))
            or (p["type"] == "LEAK" and p.get("user", "").startswith("dbxit-carol@")))
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the next sync")


@pytest.mark.integration
@pytest.mark.dropbox_sim
@pytest.mark.asyncio(loop_scope="session")
class TestDropboxSimPersonal:

    async def test_tc_dbxsim_per_001_personal_connector(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(personal_account()))
        await w.assert_matches_source("after the personal connector's first sync")
        assert w.last_report[ADMIN]["oracle"] == 4, w.last_report
        w.ops({"op": "add_file", "key": "me-new", "in": "me-dir", "name": "three.txt"},
              {"op": "delete", "item": "me-one"},
              {"op": "add_file", "key": "other-new", "in": "fromother", "name": "more.txt"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after an incremental sync of the personal account")
