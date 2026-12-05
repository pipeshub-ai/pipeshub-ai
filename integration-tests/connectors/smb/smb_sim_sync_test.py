# pyright: ignore-file

"""SMB on the simulator: first sync, other kinds of share, incremental changes, restore and full sync.

Cases are listed in SMB_SIM_ITS.md. Every change comes from the simulator's seeded ``clock/advance``, and every
expected record from its oracle.
"""

import pytest

from connectors.smb.sim_world import SmbSimWorld, succeeded

pytestmark = [pytest.mark.integration, pytest.mark.smb_sim, pytest.mark.asyncio(loop_scope="session")]

# Enough changes that the seeded batch holds every kind the assertions below need.
CHANGES = 150
NEEDED_KINDS = {
    "smb_file_created", "smb_file_edited", "smb_renamed", "smb_moved", "smb_file_deleted", "smb_folder_created",
    "smb_folder_deleted", "smb_acl_granted", "smb_acl_revoked", "smb_inheritance_broken", "smb_hidden_system",
}
EDGE_TAGS = {"wide_dir", "deep_chain", "edge_name", "hardlink", "symlink_file", "huge", "zero_byte", "offline",
             "empty_dir", "break_nosync", "deny_sync"}


def same_item_pairs(before: dict, after: dict) -> list[tuple[str, str]]:
    """(old id, new id) of the items the connector can recognise across the two states: same path, or the same file
    moved or renamed without being edited. An edit together with a move changes both identities."""
    def own(listing: dict) -> dict:
        return {r["nodeId"]: e for e, r in listing.items() if r["nodeId"] == r["dataNode"] and r["tag"] != "hidden"}

    old, new = own(before), own(after)
    pairs = []
    for node in old.keys() & new.keys():
        a, b = before[old[node]], after[new[node]]
        if a["kind"] == b["kind"] and (old[node] == new[node] or a["kind"] == "folder" or a["version"] == b["version"]):
            pairs.append((old[node], new[node]))
    return pairs


async def test_smb_sim_sync_001_first_sync_matches_oracle(smb_world: SmbSimWorld) -> None:
    w = smb_world
    assert succeeded(await w.start())
    expected = w.sim.expected()
    assert EDGE_TAGS <= {r["tag"] for r in expected.values()}, "the simulator lost an edge case this test is about"
    await w.assert_matches("first sync", expected)
    # Skipped by the walker's own rules, so a regression there must not hide behind the oracle.
    names = {e.rsplit("/", 1)[-1] for e in await w.by_external_id()}
    assert not names & {"Thumbs.db", "desktop.ini", "node_modules", ".git", "$RECYCLE.BIN", "hidden system.dat",
                        "~$Budget 2026.xlsx", "salaries.xlsx"}
    assert "hidden note.txt" in names


@pytest.mark.parametrize("share", ["home", "nas", "archive$", "dfs"])
async def test_smb_sim_sync_002_other_share_kinds(smb_world: SmbSimWorld, share: str) -> None:
    """Home folders, a case-sensitive share with access-based enumeration, a $ share and a DFS root."""
    assert succeeded(await smb_world.start(share))
    await smb_world.assert_matches(share)


@pytest.mark.parametrize("path", ["Edge cases/symlink to empty.txt", "hard link to hidden note.txt",
                                  "Edge cases/huge 0.zip", "Edge cases/O'Brien's notes.txt",
                                  "Edge cases/数据 报告.txt"])
async def test_smb_sim_sync_003_download_returns_the_files_bytes(smb_world: SmbSimWorld, path: str) -> None:
    w = smb_world
    assert succeeded(await w.start())
    ext = f"Departments/Platform/{path}"
    item = w.sim.expected()[ext]
    record = (await w.by_external_id())[ext]
    resp = w.client.stream_record(record["id"])
    assert resp.status_code == 200, resp.text[:300]
    # A symlink is listed with its own size by some servers; its content is the target's.
    assert resp.content == w.sim.content(item["dataNode"])


async def test_smb_sim_inc_001_one_sync_applies_every_kind_of_change(smb_world: SmbSimWorld) -> None:
    w = smb_world
    assert succeeded(await w.start())
    before, ids = w.sim.expected(), await w.by_external_id()
    kinds = {c["kind"] for c in w.sim.advance(CHANGES)}
    assert NEEDED_KINDS <= kinds, f"the seeded batch no longer holds {NEEDED_KINDS - kinds}"
    after = w.sim.expected()

    assert succeeded(await w.sync())
    await w.assert_matches("after one incremental sync", after)
    now = await w.by_external_id()

    pairs = same_item_pairs(before, after)
    moved = [(a, b) for a, b in pairs if a != b]
    assert moved, "no rename or move survived the batch"
    lost = [(a, b) for a, b in pairs if now[b]["id"] != ids[a]["id"]]
    assert not lost, f"{len(lost)} of {len(pairs)} items were deleted and created again: {lost[:10]}"

    edited = [b for a, b in pairs if after[b]["kind"] == "file" and before[a]["version"] != after[b]["version"]]
    assert edited
    for ext in edited:
        assert now[ext]["externalRevisionId"] != ids[ext]["externalRevisionId"], ext
        assert now[ext]["version"] > ids[ext]["version"], ext
    resp = w.client.stream_record(now[edited[0]]["id"])
    assert resp.content == w.sim.content(after[edited[0]]["dataNode"])

    live = {r["id"] for r in now.values()}
    gone = [r["id"] for r in ids.values() if r["id"] not in live]
    assert gone, "the batch deleted nothing"
    await w.assert_everyone(gone, {"admin": w.admin()}, can_open=False, label="records of deleted items")


async def test_smb_sim_inc_002_restore_brings_items_back(smb_world: SmbSimWorld) -> None:
    """The share goes back to what it was (a restore from backup): deletes return, renames revert."""
    w = smb_world
    assert succeeded(await w.start())
    original, ids = w.sim.expected(), await w.by_external_id()
    w.sim.advance(CHANGES)
    assert succeeded(await w.sync())
    changed = w.sim.expected()
    mid = await w.by_external_id()
    w.sim.reset()

    assert succeeded(await w.sync())
    await w.assert_matches("after the restore", original)
    now = await w.by_external_id()
    untouched = original.keys() & changed.keys()
    assert not [e for e in untouched if now[e]["id"] != mid[e]["id"]]
    assert original.keys() - changed.keys(), "the batch removed nothing, so nothing was restored"
    assert len(ids) == len(now)


async def test_smb_sim_full_001_full_sync_keeps_ids_and_catches_up(smb_world: SmbSimWorld) -> None:
    w = smb_world
    assert succeeded(await w.start())
    ids = await w.by_external_id()
    assert succeeded(await w.sync(full=True))
    await w.assert_matches("full sync of an unchanged share")
    now = await w.by_external_id()
    assert {e: r["id"] for e, r in now.items()} == {e: r["id"] for e, r in ids.items()}

    # Changes no incremental sync ever saw.
    before = w.sim.expected()
    w.sim.advance(CHANGES)
    after = w.sim.expected()
    assert after.keys() - before.keys() and before.keys() - after.keys()
    assert succeeded(await w.sync(full=True))
    await w.assert_matches("full sync after changes", after)
    final = await w.by_external_id()
    assert not [(a, b) for a, b in same_item_pairs(before, after) if final[b]["id"] != ids[a]["id"]]
