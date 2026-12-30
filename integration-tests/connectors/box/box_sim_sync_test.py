# pyright: ignore-file

"""
Box on the simulator – what reaches PipesHub, and when
=======================================================

Each change is made in the simulated Box, which logs it in its enterprise event stream as Box does; the next
incremental sync reads the stream. After it, the graph, the records' names and every person's access must match Box
(sim_world.py).

  TC-BOXSIM-SYNC-001  New files and folders, a new version and renames arrive; a renamed file keeps its record
  TC-BOXSIM-SYNC-002  A file moved out of a shared folder, and a folder moved into another owner's tree
  TC-BOXSIM-SYNC-003  A file and a folder trashed are removed; restored, they come back
  TC-BOXSIM-SYNC-004  A file purged from the trash, and a copy, a description change and an ownership transfer
  TC-BOXSIM-SYNC-005  Collaborations added and removed on a file and on a folder
  TC-BOXSIM-SYNC-006  A full resync keeps every record id, picks up an item and a revoke no event told of, and drops
                      what is gone
  TC-BOXSIM-SYNC-007  More changes than one event page (Box gives at most 500 events a page)
  TC-BOXSIM-SYNC-008  A full resync deletes the record of a purged file (strict xfail: it is kept, unlinked)
"""

import pytest
from connectors.box.box_sim_access_test import is_external_denial
from connectors.box.sim_instances import base_enterprise, small_enterprise
from connectors.box.sim_world import BoxWorld, is_orphan, succeeded

PURGED_KEPT = ("a full resync keeps the record of an item purged in Box: it takes the record's grants off "
               "(app/services/graph_db/common/full_sync_unlink.py, unlink_missed) but deletes no record")


@pytest.mark.integration
@pytest.mark.box_sim
@pytest.mark.asyncio(loop_scope="session")
class TestBoxSimSync:

    async def test_tc_boxsim_sync_001_new_edited_renamed(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        before = {r["externalRecordId"]: r["id"] for r in await w.records()}
        w.ops({"op": "add_folder", "key": "new_dir", "parent": "docs", "name": "Q4"},
              {"op": "add_file", "key": "new_file", "parent": "new_dir", "name": "q4-plan.md"},
              {"op": "add_file", "key": "root_file", "owner": "dan", "name": "dan-notes.txt"},
              {"op": "edit", "item": "plan"},
              {"op": "rename", "item": "spec", "name": "spec v2.md"},
              {"op": "rename", "item": "sub", "name": "Sub (renamed)"})
        assert succeeded(await w.sync())
        after = {r["externalRecordId"]: r for r in await w.records()}
        for key, name in (("spec", "spec v2.md"), ("sub", "Sub (renamed)")):
            ext = w.key(key)
            assert after[ext]["id"] == before[ext], f"{name}: a rename made a new record"
            assert after[ext]["recordName"] == name, f"{name}: the record is still named {after[ext]['recordName']}"
        await w.assert_matches_source("after new items, a new version and renames", allow=is_external_denial)

    async def test_tc_boxsim_sync_002_moves(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        w.ops({"op": "move", "item": "plan", "parent": "priv"},
              {"op": "move", "item": "sub", "parent": "mine"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after plan.txt moved into Private and Sub into Bob's", allow=is_external_denial)

    async def test_tc_boxsim_sync_003_trash_and_restore(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        before = {r["externalRecordId"]: r["id"] for r in await w.records()}
        w.ops({"op": "trash", "item": "plan"}, {"op": "trash", "item": "sub"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after plan.txt and Sub were trashed", allow=is_external_denial)
        stored = {r["externalRecordId"] for r in await w.records()}
        assert not stored & {w.key("plan"), w.key("sub"), w.key("spec")}, "trashed items are still stored"
        w.ops({"op": "restore", "item": "plan"}, {"op": "restore", "item": "sub"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after plan.txt and Sub were restored", allow=is_external_denial)
        after = {r["externalRecordId"]: r["id"] for r in await w.records()}
        assert w.key("plan") in after and w.key("plan") in before

    async def test_tc_boxsim_sync_004_purge_copy_transfer(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        w.ops({"op": "delete", "item": "uni"},
              {"op": "copy", "key": "plan_copy", "item": "plan", "parent": "mine"},
              {"op": "describe", "item": "notes", "description": "Shared notes"},
              {"op": "transfer_owner", "collab": "c-team-mia"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a purge, a copy, a description and an ownership transfer",
                                      allow=is_external_denial)
        assert w.key("uni") not in {r["externalRecordId"] for r in await w.records()}, "a purged file is still stored"

    async def test_tc_boxsim_sync_005_collaborations_added_and_removed(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        w.ops({"op": "collaborate", "key": "c-secret-carol", "item": "secret", "who": "user:carol", "role": "viewer"},
              {"op": "collaborate", "key": "c-priv-dan", "item": "priv", "who": "user:dan", "role": "editor"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after Carol was invited to secret.txt and Dan to Private",
                                      allow=is_external_denial)
        w.ops({"op": "uncollaborate", "collab": "c-secret-carol"}, {"op": "uncollaborate", "collab": "c-priv-dan"},
              {"op": "uncollaborate", "collab": "c-notes-hal"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after those invitations and Hal's on notes.txt were removed",
                                      allow=is_external_denial)

    async def test_tc_boxsim_sync_006_full_resync(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        before = {r["externalRecordId"]: r["id"] for r in await w.records()}
        # A collaboration that ends with no event (an expiry, or an event the stream lost), a new file, and a purge.
        w.ops({"op": "uncollaborate_silently", "collab": "c-docs-bob"},
              {"op": "add_file", "key": "late", "parent": "docs", "name": "late.txt"},
              {"op": "delete", "item": "flyer"})
        assert succeeded(await w.sync(full=True))
        after = {r["externalRecordId"]: r["id"] for r in await w.records()}
        kept = {ext: rid for ext, rid in before.items() if ext != w.key("flyer")}
        assert {ext: after.get(ext) for ext in kept} == kept, "a full resync changed record ids"
        assert w.key("late") in after, "the full resync missed a file it was never told of"
        await w.assert_matches_source("after a full resync",
                                      allow=lambda p: is_external_denial(p) or is_orphan(p))

    @pytest.mark.xfail(strict=True, reason=PURGED_KEPT)
    async def test_tc_boxsim_sync_008_full_resync_deletes_purged(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        # No incremental run reads the purge's events: only the full resync can find the file gone.
        w.ops({"op": "delete", "item": "flyer"})
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source("after a full resync following a purge", allow=is_external_denial)

    async def test_tc_boxsim_sync_007_more_than_one_event_page(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(small_enterprise(files=2)))
        w.ops(*[{"op": "add_file", "key": f"n{i}", "parent": "f0", "name": f"note {i:03d}.txt"} for i in range(520)])
        assert succeeded(await w.sync())
        await w.assert_matches_source("after 520 new files")
