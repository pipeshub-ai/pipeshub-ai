# pyright: ignore-file

"""
Linear on the simulator – who can open what
===========================================

Each test syncs a simulated Linear workspace, changes who may see what, syncs again, and checks that every probed
person opens in PipesHub exactly what the simulator's oracle (Linear's own visibility rules) shows them
(linear_sim_world.py). The people workspace (linear_sim_workspaces.py) has 16 people with accounts and an outsider:
members of public, private and restricted teams, a member in no team, an admin outside the private teams, guests in
one, two and no team, a suspended member, and a private team the sync account is not in.

  TC-LINSIM-ACL-001  First sync: every person opens exactly what Linear shows them (team privacy, sub-teams,
                     guests, suspended accounts, projects across a public and a private team)
  TC-LINSIM-ACL-002  The generated workspace (27 teams, 600 issues): at least 16 of its people, chosen across admins,
                     guests, suspended accounts and members of private and restricted teams
  TC-LINSIM-ACL-003  Membership changes: added to and taken off a private team, a member and a guest taken off a
                     public team, a guest added to one
  TC-LINSIM-ACL-004  Privacy changes: a public team made private, a private sub-team made public
  TC-LINSIM-ACL-005  People change: a member suspended (Linear's removal of a user), a suspended one reinstated, a
                     member turned guest, a member renamed
  TC-LINSIM-ACL-006  A project's teams change: one gains a team, one loses a team, one moves to a private team
  TC-LINSIM-ACL-007  Teams come and go: a team added, one archived, one deleted, one re-keyed
"""

from __future__ import annotations

from typing import Any

import pytest
from connectors.linear.linear_sim_workspaces import workspace
from connectors.linear.linear_sim_world import (
    GENERATED_PEOPLE,
    LinearSim,
    LinearWorld,
    Prober,
    account,
    is_example,
    succeeded,
)


def pick_generated_people(sim: LinearSim, x: dict[str, Any], n: int) -> dict[str, str]:
    """``e-mail -> why``: people of the generated workspace (example domains only), one per kind of access first
    (admins, guests in a team and in none, suspended people, members of private and of restricted teams), then one
    for each set of teams someone reads, then anyone, up to ``n``."""
    users = [u for u in x["users"] if "@" in u["email"] and is_example(u["email"]) and not u["key"].startswith("app-")]
    teams = x["teams"]
    member_of: dict[str, set[str]] = {u["email"]: set() for u in users}
    for t in teams:
        for e in t["members"]:
            if e in member_of:
                member_of[e].add(t["visibility"])
    chosen: dict[str, str] = {}
    if is_example(x["viewer"]["email"]):
        chosen[x["viewer"]["email"].lower()] = "sync account"

    def take(why: str, pool: list[dict[str, Any]], count: int = 1) -> None:
        for u in [u for u in pool if u["email"].lower() not in chosen][:count]:
            chosen[u["email"].lower()] = why

    take("admin", [u for u in users if u["admin"] and u["active"]], 2)
    take("guest in a team", [u for u in users if u["guest"] and u["active"] and member_of[u["email"]]], 2)
    take("guest in no team", [u for u in users if u["guest"] and u["active"] and not member_of[u["email"]]])
    take("suspended", [u for u in users if not u["active"]], 2)
    take("private team member", [u for u in users if u["active"] and not u["guest"]
                                 and "private" in member_of[u["email"]]], 3)
    take("restricted team member", [u for u in users if u["active"] and not u["guest"]
                                    and "restricted" in member_of[u["email"]]], 2)
    take("in no team", [u for u in users if u["active"] and not u["guest"] and not member_of[u["email"]]])
    # Then one person for each set of teams someone reads that no one chosen reads, most teams first; then anyone.
    reads = {u["email"].lower(): frozenset(t["key"] for t in teams if u["email"].lower() in
                                           {e.lower() for e in t["readers"]}) for u in users}
    seen = {reads[a] for a in chosen if a in reads}
    for address in sorted(reads, key=lambda a: (-len(reads[a]), a)):
        if len(chosen) >= n:
            break
        if address not in chosen and reads[address] not in seen:
            chosen[address] = f"reads {len(reads[address])} teams"
            seen.add(reads[address])
    for address in sorted(reads):
        if len(chosen) >= n:
            break
        chosen.setdefault(address, "member")
    return chosen


@pytest.mark.integration
@pytest.mark.linear_sim
@pytest.mark.asyncio(loop_scope="session")
class TestLinearSimAccess:

    async def test_tc_linsim_acl_001_first_sync(self, linear_world: LinearWorld) -> None:
        w = linear_world
        assert succeeded(await w.start(workspace()))
        assert len(w.probed) >= 15, f"too few people probed: {[p.email for p in w.probed]}"
        await w.assert_matches_source("after the first sync")
        # The comparison above must have had something to compare: every kind of record, and people who see
        # different things.
        kinds = {r["recordType"] for r in await w.records()}
        assert {"TICKET", "PROJECT", "LINK", "WEBPAGE", "FILE"} <= kinds, kinds
        assert len({c["linear"] for c in w.last_report.values()}) >= 5, w.last_report

    async def test_tc_linsim_acl_002_generated_workspace(self, linear_world: LinearWorld,
                                                         linear_sim: LinearSim, pipeshub_client: Any) -> None:
        w = linear_world
        linear_sim.load(None)
        # More candidates than needed: a person whose account has a password this suite does not know is passed over.
        chosen = pick_generated_people(linear_sim, linear_sim.expected(), GENERATED_PEOPLE + 10)
        accounts = {}
        for address in chosen:
            if len(accounts) < GENERATED_PEOPLE or chosen[address] != "member":
                user = account(pipeshub_client, address, f"Linear sim generated {address.split('@')[0]}")
                if user is not None:
                    accounts[address] = user
        assert len(accounts) >= GENERATED_PEOPLE, f"only {len(accounts)} people could be probed: {sorted(accounts)}"
        chosen = {a: chosen[a] for a in accounts}
        assert succeeded(await w.start(None))
        w.probed = [Prober(e, u, e) for e, u in accounts.items()] + [p for p in w.probed if p.user is None]
        await w.assert_matches_source(f"the generated workspace, {len(chosen)} people ({sorted(set(chosen.values()))})")

    async def test_tc_linsim_acl_003_membership_changes(self, linear_world: LinearWorld) -> None:
        w = linear_world
        assert succeeded(await w.start(workspace()))
        w.ops({"op": "add_member", "team": "SEC", "user": "lee"},
              {"op": "remove_member", "team": "SEC", "user": "alice"},
              {"op": "remove_member", "team": "OPS", "user": "kim"},
              {"op": "remove_member", "team": "OPS", "user": "gwen"},
              {"op": "add_member", "team": "PORTAL", "user": "gus"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after lee joined SEC, alice left it, kim and the guest gwen left OPS and "
                                      "the guest gus joined PORTAL")

    async def test_tc_linsim_acl_004_privacy_changes(self, linear_world: LinearWorld) -> None:
        w = linear_world
        assert succeeded(await w.start(workspace()))
        w.ops({"op": "set_visibility", "team": "OPS", "visibility": "private"},
              {"op": "set_visibility", "team": "ENGHR", "visibility": "public"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after OPS was made private and ENGHR public")

    async def test_tc_linsim_acl_005_people_change(self, linear_world: LinearWorld) -> None:
        w = linear_world
        assert succeeded(await w.start(workspace()))
        w.ops({"op": "deactivate_user", "user": "bob"},
              {"op": "reactivate_user", "user": "sam"},
              {"op": "set_user", "user": "dan", "guest": True},
              {"op": "set_user", "user": "kim", "name": "Kim Renamed"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after bob was suspended, sam reinstated, dan made a guest and kim renamed")

    async def test_tc_linsim_acl_006_project_teams_change(self, linear_world: LinearWorld) -> None:
        w = linear_world
        assert succeeded(await w.start(workspace()))
        w.ops({"op": "set_project_teams", "project": "p4", "teams": ["PORTAL", "OPS"]},
              {"op": "set_project_teams", "project": "p1", "teams": ["ENG"], "lead_team": "ENG"},
              {"op": "set_project_teams", "project": "p3", "teams": ["SEC"], "lead_team": "SEC"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after Portal revamp gained OPS, Launch lost OPS and Shared lost ENG")

    async def test_tc_linsim_acl_007_teams_come_and_go(self, linear_world: LinearWorld) -> None:
        w = linear_world
        assert succeeded(await w.start(workspace()))
        w.ops({"op": "add_team", "key": "NEW", "name": "New team", "members": ["sync", "kim"]},
              {"op": "add_issue", "key": "new-1", "team": "NEW", "title": "First of the new team", "creator": "kim"},
              {"op": "archive_team", "team": "QUIET"},
              {"op": "delete_team", "team": "ENGWEB"},
              {"op": "rename_team_key", "team": "OPS", "new_key": "OPX"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a team was added, QUIET archived, ENGWEB deleted and OPS re-keyed")
