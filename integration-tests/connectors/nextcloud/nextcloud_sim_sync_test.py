# pyright: ignore-file

"""
Nextcloud against the simulator: changes between syncs (marker ``nextcloud_sim``)
==================================================================================

The sync account's own connector; after each step the connector must match the simulator's oracle (sim_world.py).

  NC-SIM-SYNC-01  one incremental sync follows uploads, an edit, a rename, a move of a file and of a folder, a folder
                  copy, deletes to the trash, a restore and a purge, with unicode names; renamed and moved files
                  keep their record
  NC-SIM-SYNC-02  a full resync keeps every record id, picks up what no activity reported (a group joined), and
                  drops what no activity reported either (a group left)
  NC-SIM-SYNC-03  seeded changes of every reported kind over several epochs, one incremental sync each
  NC-SIM-SYNC-04  an activity backlog many pages long (a page of 20 rows) is caught up in one incremental sync
"""

import pytest
from connectors.nextcloud.sim_world import SYNC_EMAIL, SYNC_UID, NextcloudWorld, long_case, succeeded

pytestmark = [
    pytest.mark.integration,
    pytest.mark.nextcloud_sim,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.timeout(3600),
]

# Every change kind the simulator's clock applies that Nextcloud reports in the activity feed (a group membership
# change and a download toggle are not reported, as on a real server: NC-SIM-SYNC-02 covers them).
REPORTED_CHANGES = {"create_batch": 2, "edit": 3, "rename": 2, "move": 2, "move_storage": 1, "trash": 2,
                    "restore": 1, "purge": 1, "copy_folder": 1, "share_add": 1, "share_remove": 1, "noise": 2}


async def test_nc_sim_sync_01_incremental_follows_every_change(nextcloud_world: NextcloudWorld) -> None:
    world, sim = nextcloud_world, nextcloud_world.sim
    sync = await world.connect(SYNC_EMAIL)
    sim.mkcol(SYNC_UID, "it-sync")
    sim.mkcol(SYNC_UID, "it-sync/keep")
    for name in ("draft.md", "rename-me.txt", "move-me.txt", "trash-me.txt", "restore-me.txt", "purge-me.txt"):
        sim.put(SYNC_UID, f"it-sync/{name}", f"{name} v1")
    sim.mkcol(SYNC_UID, "it-sync/folder")
    sim.put(SYNC_UID, "it-sync/folder/inside.txt", "inside")
    assert succeeded(await world.sync(sync))
    await world.assert_matches_source("after the first files")
    before = {r["externalRecordId"]: r["id"] for r in await world.records(sync)}

    trashed = {name: world.item_at(f"it-sync/{name}")["fileId"] for name in ("restore-me.txt", "purge-me.txt")}
    for n in range(7):  # more than one upload group (Nextcloud groups at most five files in one activity)
        sim.put(SYNC_UID, f"it-sync/keep/new-{n}.txt", f"new {n}")
    sim.put(SYNC_UID, "it-sync/draft.md", "draft v2, longer than before")
    sim.move(SYNC_UID, "it-sync/rename-me.txt", "it-sync/renamed.txt")
    sim.move(SYNC_UID, "it-sync/move-me.txt", "it-sync/keep/moved.txt")
    sim.move(SYNC_UID, "it-sync/folder", "it-sync/keep/folder")
    sim.dav(SYNC_UID, "COPY", "it-sync/keep/folder", headers={
        "Destination": f"{sim.base_url}/remote.php/dav/files/{SYNC_UID}/it-sync/folder-copy"})
    sim.mkcol(SYNC_UID, "it-sync/Ünïcödé – 文件 📁")
    sim.put(SYNC_UID, "it-sync/Ünïcödé – 文件 📁/naïve #1 & ?.txt", "unicode")
    for name in ("trash-me.txt", "restore-me.txt", "purge-me.txt"):
        sim.delete(SYNC_UID, f"it-sync/{name}")
    sim.mutate({"op": "restore", "args": {"node_id": int(trashed["restore-me.txt"])}},
               {"op": "purge", "args": {"node_id": int(trashed["purge-me.txt"])}})
    assert succeeded(await world.sync(sync))
    await world.assert_matches_source("after one incremental sync")

    after = {r["externalRecordId"]: r["id"] for r in await world.records(sync)}
    for path in ("it-sync/renamed.txt", "it-sync/keep/moved.txt", "it-sync/keep/folder/inside.txt"):
        file_id = world.item_at(path)["fileId"]
        assert after[file_id] == before[file_id], f"{path}: a rename or move made a new record"


async def test_nc_sim_sync_02_full_resync_keeps_ids_and_catches_unreported(nextcloud_world: NextcloudWorld) -> None:
    world, sim = nextcloud_world, nextcloud_world.sim
    sync = await world.connect(SYNC_EMAIL)
    await world.assert_matches_source("first sync")
    before = {r["externalRecordId"]: r["id"] for r in await world.records(sync)}
    seen = {i["fileId"] for i in sim.expected(SYNC_UID)["items"]}

    # Two changes no activity reports, as on a real server: the sharer of a file shared with download disabled
    # allows download (a file the connector never synced), and the account leaves all-staff (its group shares and
    # external storage go).
    share_id = sim.share_cases()["download-disabled"][0]
    share = sim.ocs(SYNC_UID, "GET", f"shares/{share_id}")[0]
    sim.ocs(share["uid_owner"], "PUT", f"shares/{share_id}",
            {"attributes": '[{"scope":"permissions","key":"download","value":true}]'})
    sim.mutate({"op": "group_member", "args": {"uid": SYNC_UID, "gid": "all-staff", "member": False}})
    view = sim.expected(SYNC_UID)
    assert str(share["item_source"]) in {i["fileId"] for i in view["items"] if not i["downloadDisabled"]}
    left = seen - {i["fileId"] for i in view["items"]}
    assert left, "leaving all-staff should hide something"

    assert succeeded(await world.sync(sync, full=True))
    await world.assert_matches_source("full resync after unreported changes")
    after = {r["externalRecordId"]: r["id"] for r in await world.records(sync)}
    assert str(share["item_source"]) in after, "the full resync missed the file whose download was allowed"
    changed = {ext for ext in after if ext in before and after[ext] != before[ext]}
    assert not changed, f"a full resync gave {len(changed)} record(s) a new id"


async def test_nc_sim_sync_03_seeded_changes(nextcloud_world: NextcloudWorld) -> None:
    world, sim = nextcloud_world, nextcloud_world.sim
    sync = await world.connect(SYNC_EMAIL)
    await world.assert_matches_source("first sync")
    for epoch in range(3):
        applied = sim.advance(1, REPORTED_CHANGES)["applied"]
        assert applied and all(a["reported"] for a in applied), applied
        assert succeeded(await world.sync(sync))
        await world.assert_matches_source(f"after epoch {epoch + 1} ({len(applied)} changes)")


@long_case
async def test_nc_sim_sync_04_activity_backlog_paged(nextcloud_world: NextcloudWorld) -> None:
    world, sim = nextcloud_world, nextcloud_world.sim
    sync = await world.connect(SYNC_EMAIL)
    await world.assert_matches_source("first sync")
    sim.knobs(activity_max_limit=20)
    sim.mkcol(SYNC_UID, "it-backlog")
    for n in range(120):
        sim.put(SYNC_UID, f"it-backlog/file-{n:03}.txt", f"backlog {n}")
        if n % 3 == 0:
            sim.move(SYNC_UID, f"it-backlog/file-{n:03}.txt", f"it-backlog/moved-{n:03}.txt")
    assert succeeded(await world.sync(sync))
    await world.assert_matches_source("after a backlog of several activity pages")
    pages = [c for c in (sim.calls().get("calls") or []) if "activity" in str(c.get("path", ""))]
    assert len(pages) >= 3 or not pages, f"the backlog should take several activity pages, took {len(pages)}"
