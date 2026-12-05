# pyright: ignore-file

"""
Jira Data Center on the simulator – first sync, full resync, and issue security levels
======================================================================================

One connector over the whole site (jdc_sim_world.py). Every probed person (at least 15: the connector's account, a
deactivated and an unlicensed account, a user named as a Browse holder, a project lead, a project-role and a group
member, one person per distinct view, a PipesHub user who is not on the site, the creator) lists exactly the issues and
attachments Jira lets them browse.

  TC-JDCSIM-ACC-001  First sync of the whole site, issue security level members readable: parity, kind by kind
  TC-JDCSIM-RES-001  A full resync keeps record ids, picks up an issue no incremental sync could see (restored from the
                     archive with its old `updated`), drops a deleted one
  TC-JDCSIM-ACC-002  Level members unreadable (Data Center's documented API has no route for them): every issue at a
                     security level is closed to everyone (strict xfail, leveled-issues-closed-without-level-members)
  TC-JDCSIM-ACC-009  A `user` Browse holder named by its username, not its key: that user, the connector's own account
                     among them, is denied the project (strict xfail, user-holder-named-by-username)
"""

from __future__ import annotations

import pytest
from connectors.jira_dc.jdc_sim_world import (
    JiraDcSimWorld,
    KnownBug,
    World,
    raise_known,
)


@pytest.mark.integration
@pytest.mark.jira_dc_sim
@pytest.mark.asyncio(loop_scope="session")
class TestJiraDcSimAccess:

    async def test_tc_jdcsim_acc_001_first_sync(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        assert str(await w.start()).lower() == "succeeded"
        counts = await w.assert_matches_source("TC-JDCSIM-ACC-001 first sync")
        people = [v for v in w.people if v.category not in ("creator",)]
        assert len(people) >= 15, f"only {len(people)} people probed: {[(v.email, v.category) for v in people]}"
        categories = {v.category for v in w.people}
        for wanted in ("sync-account", "not-on-site", "deactivated", "unlicensed", "creator"):
            assert wanted in categories, f"no {wanted} person probed: {sorted(categories)}"
        # A view that holds nothing proves little: most people browse something, some nothing.
        assert sum(1 for c in counts.values() if c["issue"]) >= 8, counts
        assert any(not c["issue"] for c in counts.values()), counts
        world = World.read(w.sim)
        assert any(t.get("level") is not None for t in world.issues.values()), "no issue at a security level"

    async def test_tc_jdcsim_res_001_full_resync(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        if not w.connector_id:
            assert str(await w.start()).lower() == "succeeded"
        before = {str(r["ext"]): r["id"] for r in await w.records()}
        expected = w.sim.expected()
        restorable = None
        for iid in expected["archived_ticket_ids"]:  # an archived issue of a live project: restoring it leaves its `updated` as it was
            issue = w.sim.jira("GET", f"/rest/api/2/issue/{iid}", ok=(200, 404), params={"fields": "project"})
            if issue and issue.get("key"):
                restorable = issue["key"]
                break
        if restorable:
            w.sim.mutate({"op": "issue_restore", "issue": restorable})
        world = World.read(w.sim)
        victim = max((i for i in world.issues if world.issues[i]["files"] and not world.issues[i].get("parent_id")),
                     key=int)
        victim_key = world.issues[victim]["key"]
        w.delete_issue(victim_key)
        await w.sync(full=True)
        await w.assert_matches_source("TC-JDCSIM-RES-001 full resync")
        after = {str(r["ext"]): r["id"] for r in await w.records()}
        moved = {ext: (rid, after[ext]) for ext, rid in before.items() if ext in after and after[ext] != rid}
        assert not moved, f"a full resync gave records new ids: {list(moved.items())[:10]}"
        assert victim not in after, f"deleted issue {victim_key} still has a live record"
        if restorable:
            assert World.read(w.sim).by_key(restorable) in after, f"restored issue {restorable} was not picked up"
        else:
            pytest.skip("no archived issue of a live project to restore: the pick-up half was not exercised")

    @pytest.mark.xfail(strict=True, raises=KnownBug, reason="leveled-issues-closed-without-level-members")
    async def test_tc_jdcsim_acc_002_levels_unreadable(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        w.remove()
        w.sim.reset()
        w.sim.switches(level_members=False)
        assert str(await w.start()).lower() == "succeeded"
        await w.assert_matches_source("TC-JDCSIM-ACC-002 level members unreadable")
        leveled = {i for i, t in World.read(w.sim).issues.items() if t.get("level") is not None}
        assert leveled, "no issue at a security level"
        assert all(p.get("id") in leveled for p in w.known_seen), w.known_seen[:5]
        raise_known(w, "leveled-issues-closed-without-level-members")

    @pytest.mark.xfail(strict=True, raises=KnownBug, reason="user-holder-named-by-username")
    async def test_tc_jdcsim_acc_009_user_holder_by_username(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        w.remove()
        w.sim.reset()
        w.sim.switches(holder_user_parameter="name")
        assert str(await w.start()).lower() == "succeeded"
        await w.assert_matches_source("TC-JDCSIM-ACC-009 user holders named by username")
        raise_known(w, "user-holder-named-by-username")
