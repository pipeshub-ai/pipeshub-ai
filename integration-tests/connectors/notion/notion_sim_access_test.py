# pyright: ignore-file

"""
Notion on the simulator – who can open what
===========================================

Each test builds its own tree in the simulated workspace (notion_sim_world.py: an open teamspace with a private
page, a page shared with a guest and a database with a restricted row; a closed teamspace for two members with a
page shared with a guest; a private teamspace with a published page; a teamspace not shared with the connector's
integration, one page under it shared directly), syncs, changes it, syncs again, and checks that every probed
person (15 people of every kind, the creator and the simulator's existing members named in
NOTION_SIM_EXTRA_USERS) opens in PipesHub exactly what the connector's access mode lets them read.

Workspace mode (every listed member reads everything shared with the integration):
  TC-NSIM-ACC-001  First sync: members open every shared page and data source, guests, removed people and
                   outsiders nothing; pages not shared with the integration are not synced, a page shared directly
                   deep inside an unshared teamspace is. Reports the mode's gap against Notion's own readers.
  TC-NSIM-ACC-002  Membership changes: a member removed from the workspace loses everything, a guest made a
                   member gains everything, a new member who was never seen gains everything

Per-user mode (each person connects their own Notion account; Notion's own model for them):
  TC-NSIM-ACC-003  First sync: every connected member opens exactly what Notion lets them read (closed and private
                   teamspaces, private pages, a restricted row, a published page, pages outside the integration's
                   share); members who never connected, guests and outsiders nothing
  TC-NSIM-ACC-004  Page-level sharing: a grant on a page reaches its subtree, a revoke takes it away, a page made
                   private stops inheriting, a page moved from the open into the closed teamspace takes the closed
                   teamspace's readers
  TC-NSIM-ACC-005  A member removed from the workspace (their token stops working) and a member whose token is
                   revoked lose everything; one who connects later gains what they read
"""

import logging

import pytest

from connectors.notion.notion_sim_world import LONG, NotionSimWorld, email_of

logger = logging.getLogger("notion-sim")

pytestmark = [pytest.mark.integration, pytest.mark.notion_sim, pytest.mark.asyncio(loop_scope="session")]

# Who connects their own account in the per-user tests: every member with an account but ``nopat``.
CONNECTING = ("owner", "closed", "private", "plain", "rows", "mover", "leaver")


def succeeded(outcome: object) -> bool:
    return str(outcome).lower() == "succeeded"


class TestNotionSimWorkspaceAccess:

    async def test_tc_nsim_acc_001_first_sync(self, notion_sim_world: NotionSimWorld) -> None:
        w = notion_sim_world
        tree = w.build()
        assert succeeded(await w.start())
        counts = await w.assert_matches("TC-NSIM-ACC-001 first sync")
        ids, _ = w.model()
        assert tree["direct"] in ids and tree["unshared_a"] not in ids and tree["unshared"] not in ids
        assert counts[email_of("plain")][0] == len(ids) and counts[email_of("guest1")][0] == 0
        gap = w.notion_gap()
        logger.info("TC-NSIM-ACC-001 workspace mode against Notion's readers, (person, record) pairs: %s", gap)
        # By design: the integration cannot learn who reads a page, so members read what Notion restricts and
        # guests read nothing (the per-user mode is the answer to both).
        assert set(gap) <= {"OVER", "UNDER"} and gap.get("OVER"), gap

    async def test_tc_nsim_acc_002_membership_changes(self, notion_sim_world: NotionSimWorld) -> None:
        w = notion_sim_world
        w.build()
        assert succeeded(await w.start())
        await w.assert_matches("TC-NSIM-ACC-002 before")
        w.sim.member(email_of("leaver"), "Nsim leaver", active=False)
        w.sim.member(email_of("guest2"), "Nsim guest2", guest=False)
        w.sim.member(email_of("gone"), "Nsim gone", active=True)
        assert succeeded(await w.sync())
        counts = await w.assert_matches("TC-NSIM-ACC-002 after a removal, a promotion and a return")
        assert counts[email_of("leaver")][0] == 0 and counts[email_of("guest2")][0] > 0
        assert counts[email_of("gone")][0] > 0


class TestNotionSimPerUserAccess:

    async def test_tc_nsim_acc_003_first_sync(self, notion_sim_world: NotionSimWorld) -> None:
        w = notion_sim_world
        tree = w.build()
        await w.start(mode="per_user")
        w.connect(*CONNECTING)
        assert succeeded(await w.sync())
        counts = await w.assert_matches("TC-NSIM-ACC-003 first per-user sync")
        # The model is Notion's: the closed teamspace's member reads less than the owner, a plain member less
        # than both, and the unshared teamspace's pages reach the members who read them.
        assert counts[email_of("owner")][1] > counts[email_of("closed")][1] > counts[email_of("plain")][1] > 0
        ids, readers = w.model()
        assert tree["unshared_a"] in ids and email_of("plain") in readers[tree["unshared_a"]]
        assert readers[tree["row2"]] == {email_of("rows")}
        assert counts[email_of("nopat")][0] == 0 and counts[email_of("guest1")][0] == 0

    @LONG
    async def test_tc_nsim_acc_004_page_sharing(self, notion_sim_world: NotionSimWorld) -> None:
        w = notion_sim_world
        tree = w.build()
        await w.start(mode="per_user")
        w.connect(*CONNECTING)
        assert succeeded(await w.sync())
        await w.assert_matches("TC-NSIM-ACC-004 before")
        w.sim.set_access(tree["closed_a"], grant=[email_of("plain")])
        w.sim.set_access(tree["secret"], grant=[email_of("mover")])
        w.sim.set_access(tree["open_a1"], restricted=True, grant=[email_of("owner")])
        w.move("guest2_page", "closed")
        assert succeeded(await w.sync())
        counts = await w.assert_matches("TC-NSIM-ACC-004 after grants, a restriction and a move")
        _, readers = w.model()
        assert email_of("plain") in readers[tree["closed_a1"]] and email_of("plain") not in readers[tree["open_a2"]]
        w.sim.set_access(tree["closed_a"], revoke=[email_of("plain")])
        w.sim.set_access(tree["secret"], revoke=[email_of("mover")])
        assert succeeded(await w.sync())
        after = await w.assert_matches("TC-NSIM-ACC-004 after the revokes")
        assert after[email_of("plain")][0] < counts[email_of("plain")][0]

    @LONG
    async def test_tc_nsim_acc_005_removed_and_revoked(self, notion_sim_world: NotionSimWorld) -> None:
        w = notion_sim_world
        w.build()
        await w.start(mode="per_user")
        w.connect(*(k for k in CONNECTING if k != "plain"))
        assert succeeded(await w.sync())
        await w.assert_matches("TC-NSIM-ACC-005 before")
        w.sim.member(email_of("leaver"), "Nsim leaver", active=False)
        w.revoke("mover")
        w.connect("plain")
        await w.sync()
        counts = await w.assert_matches("TC-NSIM-ACC-005 after a removal, a revoked token and a new connection")
        assert counts[email_of("leaver")][0] == 0 and counts[email_of("mover")][0] == 0
        assert counts[email_of("plain")][0] > 0
