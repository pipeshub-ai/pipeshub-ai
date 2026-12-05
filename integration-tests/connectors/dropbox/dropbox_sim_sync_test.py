# pyright: ignore-file

"""
Dropbox on the simulator – incremental and full syncs
=====================================================

Each test changes the simulated team the way people do, runs the sync the schedule would (incremental: each member's
``files/list_folder/continue`` cursor and the team's activity log), and checks the graph and every person's access
against the simulator's oracle (sim_world.py).

  TC-DBXSIM-SYNC-001  New folder and files, a new version, a file and a folder renamed: a rename keeps the record
  TC-DBXSIM-SYNC-002  Moves: a home file into a shared folder, a shared file into a home, a folder across team folders
  TC-DBXSIM-SYNC-003  A file and a folder's tree deleted, then restored
  TC-DBXSIM-SYNC-004  A file deleted and a new one made at the same path (a new Dropbox id)
  TC-DBXSIM-SYNC-005  A full resync keeps record ids, picks up a file it never saw, and drops a deleted one
  TC-DBXSIM-SYNC-006  Every list_folder cursor expires (reset): the next incremental sync still ends right
  TC-DBXSIM-SYNC-007  A change made while the first sync runs is picked up by the next one
"""

import pytest
from connectors.dropbox.sim_instances import base_team
from connectors.dropbox.sim_world import DropboxWorld, long_case, succeeded


@pytest.mark.integration
@pytest.mark.dropbox_sim
@pytest.mark.asyncio(loop_scope="session")
class TestDropboxSimSync:

    async def test_tc_dbxsim_sync_001_new_edited_renamed(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team()))
        before = {r["externalRecordId"]: r["id"] for r in await w.records()}
        w.ops({"op": "add_folder", "key": "q4", "in": "projects", "name": "Q4"},
              {"op": "add_file", "key": "q4-plan", "in": "q4", "name": "q4-plan.md"},
              {"op": "add_file", "key": "alice-new", "in": "home:alice", "name": "new.txt"},
              {"op": "add_file", "key": "design-new", "in": "brand", "name": "fonts.txt"},
              {"op": "edit", "item": "spec"},
              {"op": "rename", "item": "logo", "name": "logo v2.png"},
              {"op": "rename", "item": "plans", "name": "Plans (old)"})
        assert succeeded(await w.sync())
        after = {r["externalRecordId"]: r for r in await w.records()}
        for key, name in (("logo", "logo v2.png"), ("plans", "Plans (old)"), ("spec", "spec.md")):
            ext = w.key(key)
            assert after[ext]["id"] == before[ext], f"{name}: the change made a new record"
            assert after[ext]["recordName"] == name, f"{name}: the record is named {after[ext]['recordName']}"
        await w.assert_matches_source("after new items, a new version and renames")

    @long_case
    async def test_tc_dbxsim_sync_002_moves(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team()))
        before = {r["externalRecordId"]: r["id"] for r in await w.records()}
        w.ops({"op": "move", "item": "q3", "to": "design"},
              {"op": "move", "item": "palette", "to": "home:alice"},
              {"op": "move", "item": "internal", "to": "handbook"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after q3.md moved into Design, palette.md into alice's home and Internal into "
                                      "Handbook")
        after = {r["externalRecordId"]: r["id"] for r in await w.records()}
        for key in ("q3", "palette", "plan"):
            assert after.get(w.key(key)) == before[w.key(key)], f"{key}: a move made a new record"

    async def test_tc_dbxsim_sync_003_delete_and_restore(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team()))
        w.ops({"op": "delete", "item": "todo"}, {"op": "delete", "item": "brand"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after todo.txt and Brand were deleted")
        stored = {r["externalRecordId"] for r in await w.records()}
        assert not stored & {w.key("todo"), w.key("brand"), w.key("palette")}, "deleted items are still stored"
        w.ops({"op": "restore", "item": "todo"}, {"op": "restore", "item": "palette"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after todo.txt and palette.md (with Brand) were restored")
        assert await w.record_of("palette") is not None, "a restored file has no record"

    @long_case
    async def test_tc_dbxsim_sync_004_replaced_at_same_path(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team()))
        old = w.key("spec")
        w.ops({"op": "replace", "item": "spec", "new_key": "spec2"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after spec.md was deleted and a new spec.md made in its place")
        stored = {r["externalRecordId"] for r in await w.records()}
        assert old not in stored and w.key("spec2") in stored, "the replaced file kept its record or the new one has none"

    async def test_tc_dbxsim_sync_005_full_resync(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team()))
        before = {r["externalRecordId"]: r["id"] for r in await w.records()}
        w.ops({"op": "add_file", "key": "late", "in": "projects", "name": "late.txt"},
              {"op": "delete", "item": "guide"})
        assert succeeded(await w.sync(full=True))
        after = {r["externalRecordId"]: r["id"] for r in await w.records()}
        kept = {ext: rid for ext, rid in before.items() if ext != w.key("guide")}
        assert {ext: after.get(ext) for ext in kept} == kept, "a full resync changed record ids"
        assert w.key("late") in after, "the full resync missed a file it was never told of"
        await w.assert_matches_source("after a full resync")

    @long_case
    async def test_tc_dbxsim_sync_006_cursor_reset(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team()))
        expired = w.sim.call("POST", "/_sim/dropbox/cursors/expire", {})["expired"]
        assert expired, "the first sync left no cursor to expire"
        w.ops({"op": "add_file", "key": "after-reset", "in": "design", "name": "after reset.txt"},
              {"op": "delete", "item": "draft"},
              {"op": "rename", "item": "q3", "name": "q3 (final).md"})
        await w.sync()
        await w.assert_matches_source("after every cursor was reset and the team changed")

    @long_case
    async def test_tc_dbxsim_sync_007_change_during_first_sync(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        await w.start(base_team(), enable=False)
        # Just before the connector's third folder listing: it may or may not see it in this run.
        w.sim.call("POST", "/_sim/dropbox/deferred", {"route": "files/list_folder$", "after": 3, "ops": [
            {"op": "add_file", "key": "mid", "in": "projects", "name": "mid-sync.txt"},
            {"op": "folder_add_member", "folder": "design", "principal": "user:ned", "access": "viewer"}]})
        await w.enable()
        assert w.sim.call("GET", "/_sim/dropbox/deferred")["applied"], "the change was never applied"
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a change during the first sync and one more sync")
