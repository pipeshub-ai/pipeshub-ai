# pyright: ignore-file

"""
OneDrive on the Microsoft Graph simulator: what changes reach PipesHub, and when
================================================================================

Each test syncs once, changes the simulated organisation, syncs again (incremental unless it says full) and then
compares every probed person with Microsoft (graph_sim_world.GraphWorld.assert_matches_source).

  TC-ODSIM-SYNC-001  Content: an edit, a new file, a rename (same record, new name), a move between folders, a delete to
                     the recycle bin, a restore from it and a permanent delete
  TC-ODSIM-SYNC-002  Sharing: a file or folder shared with a person, a sharing link (specific people, organization,
                     anyone) made and redeemed, a share removed, inheritance restored on an item that broke it, a link
                     that expires
  TC-ODSIM-SYNC-003  People: a group gains and loses a member, a person is disabled and another enabled again, a drive
                     is locked and another unlocked, an owner loses their licence
  TC-ODSIM-SYNC-004  Full resync: the same record ids, a file added while the connector was not looking picked up,
                     permanently deleted items gone for everyone
"""

import pytest

from connectors.onedrive.graph_sim_world import GraphWorld, onedrive_known, succeeded


async def _first_sync(w: GraphWorld) -> dict[str, str]:
    assert succeeded(await w.start())
    return {r["externalRecordId"]: r["id"] for r in await w.records()}


def _items(changes: dict[str, list[dict]], kind: str) -> set[str]:
    return {c["item"] for c in changes.get(kind, []) if "item" in c}


@pytest.mark.integration
@pytest.mark.onedrive_sim
@pytest.mark.asyncio(loop_scope="session")
class TestOneDriveSimSync:

    async def test_tc_odsim_sync_001_content_changes(self, onedrive_sim_world: GraphWorld) -> None:
        w = onedrive_sim_world
        before = await _first_sync(w)
        reach = w.oracle().reach
        changes = w.sim.advance(od_file_edit=3, od_file_add=3, od_item_rename=3, od_item_move=2, od_item_delete=3,
                                od_item_restore=1, od_item_purge=2)
        assert succeeded(await w.sync())
        after = {r["externalRecordId"]: r for r in await w.records()}
        renamed = [c for c in changes.get("od_item_rename", []) if c["item"] in reach and c["item"] in after]
        for c in renamed:
            assert after[c["item"]]["id"] == before[c["item"]], f"renamed {c['item']} got a new record"
            assert after[c["item"]]["recordName"] == c["name"], f"{c['item']} kept its old name"
        assert not _items(changes, "od_item_purge") & set(after), "a permanently deleted item kept its record"
        await w.assert_matches_source(f"after content changes {sorted(changes)}", allow=onedrive_known(w))

    async def test_tc_odsim_sync_002_sharing_changes(self, onedrive_sim_world: GraphWorld) -> None:
        w = onedrive_sim_world
        await _first_sync(w)
        changes = w.sim.advance(od_share_user=3, od_share_link=3, od_unshare=3, od_inherit_restore=2, od_link_expire=1)
        assert succeeded(await w.sync())
        await w.assert_matches_source(f"after sharing changes {sorted(changes)}", allow=onedrive_known(w))

    async def test_tc_odsim_sync_003_people_changes(self, onedrive_sim_world: GraphWorld) -> None:
        w = onedrive_sim_world
        await _first_sync(w)
        changes = w.sim.advance(group_member_add=2, group_member_remove=2, user_block=1, user_unblock=1,
                                od_drive_lock=1, od_drive_unlock=1, od_license_remove=1)
        assert succeeded(await w.sync())
        await w.assert_matches_source(f"after people changes {changes}", allow=onedrive_known(w))

    async def test_tc_odsim_sync_004_full_resync(self, onedrive_sim_world: GraphWorld) -> None:
        w = onedrive_sim_world
        before = await _first_sync(w)
        changes = w.sim.advance(od_file_add=3, od_item_delete=3, od_item_purge=2)
        assert succeeded(await w.sync(full=True))
        after = {r["externalRecordId"]: r["id"] for r in await w.records()}
        reach = w.oracle().reach
        added = _items(changes, "od_file_add") & reach
        assert added <= set(after), f"a full resync did not pick up {sorted(added - set(after))}"
        kept = set(before) & set(after)
        assert all(before[e] == after[e] for e in kept), "a full resync changed record ids"
        # Purged items: a full sync unlinks what it no longer sees (deleting it only outside fullSyncDelete's default
        # dry run), so the comparison checks nobody can open them.
        await w.assert_matches_source("after a full resync", allow=onedrive_known(w))
