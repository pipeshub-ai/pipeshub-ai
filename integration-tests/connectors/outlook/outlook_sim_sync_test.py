# pyright: ignore-file

"""
Outlook on the Microsoft Graph simulator: what changes reach PipesHub, and when
===============================================================================

Each test syncs once, changes the simulated organisation, syncs again (incremental unless it says full) and then
compares every probed person with Microsoft (graph_sim_world.GraphWorld.assert_matches_source).

  TC-OLSIM-SYNC-001  Mail: new mail and replies, an update, a draft edit, a move between folders (same record), a delete
                     to Deleted Items (leaves PipesHub), a permanent delete, an attachment added and one removed
  TC-OLSIM-SYNC-002  Folders: a folder made, renamed, moved and deleted, with the mail in them
  TC-OLSIM-SYNC-003  Groups and people: a new conversation and a new post, a conversation deleted, a group gains and
                     loses a member, a person is disabled, a mailbox loses its licence and another gets one, a delegate
                     and a shared folder added and removed (still nobody's mail but the owner's)
  TC-OLSIM-SYNC-004  Full resync: the same record ids, mail that arrived while the connector was not looking picked up,
                     permanently deleted mail gone for everyone
  TC-OLSIM-SYNC-005  A group conversation deleted in Microsoft 365 leaves PipesHub [known bug: strict xfail]
"""

from collections.abc import Callable

import pytest

from connectors.onedrive.graph_sim_world import Difference, GraphWorld, succeeded


async def _first_sync(w: GraphWorld) -> dict[str, str]:
    assert succeeded(await w.start())
    return {r["externalRecordId"]: r["id"] for r in await w.records()}


async def deleted_conversations(w: GraphWorld) -> Callable[[Difference], bool]:
    """STALE on a post of a deleted conversation: the connector never notices a thread was deleted
    (OutlookConnector._sync_group_conversations reads threads delivered since the last run). TC-OLSIM-SYNC-005."""
    posts = {r["externalRecordId"] for r in await w.records() if r["recordType"] == "GROUP_MAIL"}
    return lambda p: p.kind == "STALE" and p.item.split(" ")[0] in posts


def _messages(changes: dict[str, list[dict]], kind: str) -> set[str]:
    return {c["message"] for c in changes.get(kind, []) if "message" in c}


@pytest.mark.integration
@pytest.mark.outlook_sim
@pytest.mark.asyncio(loop_scope="session")
class TestOutlookSimSync:

    async def test_tc_olsim_sync_001_mail_changes(self, outlook_sim_world: GraphWorld) -> None:
        w = outlook_sim_world
        before = await _first_sync(w)
        changes = w.sim.advance(mail_new=4, mail_reply=2, mail_update=2, mail_move=3, mail_delete=3, mail_purge=2,
                                attachment_add=2, attachment_remove=1)
        assert succeeded(await w.sync())
        after = {r["externalRecordId"]: r["id"] for r in await w.records()}
        moved = _messages(changes, "mail_move") & set(before) & set(after)
        assert all(after[m] == before[m] for m in moved), "a moved mail got a new record"
        await w.assert_matches_source(f"after mail changes {sorted(changes)}")

    async def test_tc_olsim_sync_002_folder_changes(self, outlook_sim_world: GraphWorld) -> None:
        w = outlook_sim_world
        await _first_sync(w)
        changes = w.sim.advance(mail_folder_create=2, mail_folder_rename=2, mail_folder_move=2, mail_folder_delete=2)
        assert succeeded(await w.sync())
        await w.assert_matches_source(f"after folder changes {sorted(changes)}")

    async def test_tc_olsim_sync_003_groups_and_people(self, outlook_sim_world: GraphWorld) -> None:
        w = outlook_sim_world
        await _first_sync(w)
        changes = w.sim.advance(thread_new=2, post_new=2, thread_delete=1, group_member_add=2, group_member_remove=2,
                                user_block=1, mailbox_unlicense=1, mailbox_license=1, mailbox_delegate_add=2,
                                mailbox_delegate_remove=1, mail_folder_share_add=2, mail_folder_share_remove=1)
        assert succeeded(await w.sync())
        await w.assert_matches_source(f"after group and people changes {sorted(changes)}",
                                      allow=await deleted_conversations(w))

    async def test_tc_olsim_sync_004_full_resync(self, outlook_sim_world: GraphWorld) -> None:
        w = outlook_sim_world
        before = await _first_sync(w)
        changes = w.sim.advance(mail_new=3, mail_purge=2)
        assert succeeded(await w.sync(full=True))
        after = {r["externalRecordId"]: r["id"] for r in await w.records()}
        reach = w.oracle().reach
        new = _messages(changes, "mail_new") & reach
        assert new <= set(after), f"a full resync did not pick up {sorted(new - set(after))}"
        kept = set(before) & set(after)
        assert all(before[e] == after[e] for e in kept), "a full resync changed record ids"
        await w.assert_matches_source("after a full resync")

    @pytest.mark.xfail(strict=True, reason=(
        "OutlookConnector reads a group's threads delivered since the last run and has no path for a deleted "
        "thread, so its posts stay visible to the group's members"))
    async def test_tc_olsim_sync_005_deleted_conversation_leaves(self, outlook_sim_world: GraphWorld) -> None:
        w = outlook_sim_world
        before = await _first_sync(w)
        posts = w.sim.group_posts()
        deleted = w.sim.advance(thread_delete=2).get("thread_delete", [])
        assert succeeded(await w.sync())
        gone = set(posts) - set(w.sim.group_posts())
        assert gone and gone <= set(before), f"the deleted conversations {deleted} had no synced posts"
        shown = {e: {r for r in w.kh_listing(u)} & {before[g] for g in gone} for e, u in w.people.items()}
        shown = {e: s for e, s in shown.items() if s}
        assert not shown, f"posts of deleted conversations still show: {dict(list(shown.items())[:3])}"
