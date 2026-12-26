# pyright: ignore-file

"""
Google Drive (Workspace) on the simulator: what changes reach PipesHub, and when
===============================================================================

Each test syncs once, changes the simulated account, syncs again (incremental unless it says full) and then
compares every probed person with Google (drive_sim_world.DriveWorld.assert_matches_source).

  TC-GDSIM-SYNC-001  Content: a new name keeps its record, new content, a move inside My Drive, the trash, a restore
                     from the trash and a permanent delete
  TC-GDSIM-SYNC-002  Sharing: a person, a group, the domain and "anyone" granted and revoked; a link share made
                     discoverable and back; limited access turned on and off on a folder
  TC-GDSIM-SYNC-003  People: a group gains and loses a member, a shared drive gains and loses a member, a person is
                     suspended, a file changes owner
  TC-GDSIM-SYNC-004  Moves between My Drive and a shared drive, both ways, with their subtrees
  TC-GDSIM-SYNC-005  Full resync: the same record ids, an item created where only a full read finds it picked up,
                     deleted items gone
"""

import pytest

from connectors.google_drive_workspace.drive_sim_world import (
    DriveWorld,
    succeeded,
    unreadable_discoverable_share,
)


async def _first_sync(w: DriveWorld) -> dict[str, str]:
    assert succeeded(await w.start())
    return {r["externalRecordId"]: r["id"] for r in await w.records()}


def _in_reach_file(w: DriveWorld, person: str) -> str:
    """A file the person may open and the connector reaches: changes to it must show."""
    must, _, _ = w.oracle(None)
    meta = w.meta(sorted(must[person])[:40], {i: person for i in must[person]})
    return next(i for i in sorted(must[person])[:40] if meta[i].get("mimeType", "").find("folder") < 0)


@pytest.mark.integration
@pytest.mark.google_drive_workspace_sim
@pytest.mark.asyncio(loop_scope="session")
class TestGoogleDriveSimSync:

    async def test_tc_gdsim_sync_001_content_changes(self, drive_world: DriveWorld) -> None:
        w = drive_world
        before = await _first_sync(w)
        must, synced = w.oracle()[0], w.synced_people()
        person = next(e for e in sorted(w.people) if e in synced and len(must[e]) > 5)
        target = _in_reach_file(w, person)
        applied = w.sim.advance({"kind": "rename", "params": {"file": target, "name": "Renamed by the IT ü.pdf"}},
                                counts={"edit": 3, "move_folder": 2, "trash": 3, "untrash": 2, "delete_forever": 2})
        assert succeeded(await w.sync())
        after = {r["externalRecordId"]: r for r in await w.records()}
        assert after[target]["id"] == before[target], "a renamed file kept its record"
        assert after[target]["recordName"] == "Renamed by the IT ü.pdf"
        w.forget_meta()
        await w.assert_matches_source(f"after content changes {sorted(applied)}", allow=unreadable_discoverable_share(w))

    async def test_tc_gdsim_sync_002_sharing_changes(self, drive_world: DriveWorld) -> None:
        w = drive_world
        await _first_sync(w)
        must, _, _ = w.oracle()
        synced = w.synced_people()
        # A probed person is given, by name, a My Drive file someone else may open and they may not.
        person = next(e for e in sorted(w.people) if e in synced)
        readers = {i: e for e, ids in must.items() if e != person for i in ids if i not in must[person]}
        meta = w.meta(sorted(readers)[:60], readers)
        grant = next(i for i in sorted(readers)[:60] if not meta[i].get("driveId"))
        w.sim.advance({"kind": "share_user", "params": {"file": grant, "email": person}},
                      counts={"unshare_user": 3, "share_group": 2, "unshare_group": 2, "share_domain_discoverable": 2,
                              "unshare_domain": 2, "share_anyone_discoverable": 1, "unshare_anyone": 1,
                              "discoverable_on": 1, "discoverable_off": 1, "limited_on": 1, "limited_off": 1})
        assert succeeded(await w.sync())
        must, _, _ = w.oracle()
        assert grant in must[person]
        await w.assert_matches_source("after sharing changes", allow=unreadable_discoverable_share(w))

    async def test_tc_gdsim_sync_003_people_changes(self, drive_world: DriveWorld) -> None:
        w = drive_world
        await _first_sync(w)
        admin = w.sim.admin()
        victim = next(e for e in sorted(w.people) if e in w.synced_people() and e != admin)
        idx = next(u["idx"] for u in w.sim.users() if u["email"].lower() == victim)
        w.sim.advance({"kind": "user_suspend", "params": {"person": idx}},
                      counts={"group_member_add": 2, "group_member_remove": 2, "drive_member_add": 2,
                              "drive_member_remove": 2, "transfer_owner": 2})
        assert succeeded(await w.sync())
        assert not w.oracle()[0][victim], "the simulator still lets a suspended person read"
        await w.assert_matches_source(f"after {victim} was suspended and memberships changed",
                                      allow=unreadable_discoverable_share(w))

    async def test_tc_gdsim_sync_004_moves_between_drives(self, drive_world: DriveWorld) -> None:
        w = drive_world
        await _first_sync(w)
        w.sim.advance(counts={"move_drive": 3})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after folders moved between My Drive and shared drives",
                                      allow=unreadable_discoverable_share(w))

    async def test_tc_gdsim_sync_005_full_resync(self, drive_world: DriveWorld) -> None:
        w = drive_world
        before = await _first_sync(w)
        gone = w.sim.advance(counts={"delete_forever": 2}).get("delete_forever", [])
        owner = next(e for e in sorted(w.people) if e in w.synced_people())
        new = w.sim.create_file(owner, "Created before the full resync")
        assert succeeded(await w.sync(full=True))
        after = {r["externalRecordId"]: r["id"] for r in await w.records()}
        assert new in after, "a full resync did not pick up a new item"
        kept = set(before) & set(after)
        assert all(before[e] == after[e] for e in kept), "a full resync changed record ids"
        assert not {g["file"] for g in gone} & set(after), "a permanently deleted item kept its record"
        await w.assert_matches_source("after a full resync", allow=unreadable_discoverable_share(w))
