# pyright: ignore-file

"""Jira Cloud against the simulator: after a first sync, and after a full resync, every probed person lists exactly
the issues Jira shows them (``jira_sim_world.py`` says how a test decides).

  TC-JSIM-ACC-001  first sync of the smallest project of every access pattern the site has (Browse through a group,
                   a project role, the project lead, the reporter, a single user, product access, any logged-in
                   user, anyone, nobody, a mix) and the smallest one with issue security levels: issue and
                   attachment parity for at least 15 people (members, inactive, unlicensed, the connector's account,
                   someone not on the site, the creator)
  TC-JSIM-RES-001  a full resync keeps every record id, loses nothing and serves the same people the same issues
"""

from __future__ import annotations

from typing import Any

import pytest

from connectors.jira.jira_sim_world import JiraSimWorld, pick_projects

pytestmark = [pytest.mark.integration, pytest.mark.jira_sim, pytest.mark.asyncio(loop_scope="session")]


class TestJiraSimAccess:
    async def test_tc_jsim_acc_001_first_sync_parity(self, jira_sim_world: JiraSimWorld) -> None:
        projects = pick_projects(jira_sim_world.sim)
        assert len(projects) >= 4, f"the site has too few access patterns to test: {projects}"
        outcome = await jira_sim_world.start(projects.values())
        assert str(outcome).lower() == "succeeded", f"first sync ended {outcome!r}"
        assert len(jira_sim_world.people) >= 15, [v.email for v in jira_sim_world.people]
        counts = await jira_sim_world.assert_matches_source(f"TC-JSIM-ACC-001 first sync of {projects}")
        assert any(counts.values()), "nobody sees anything: the comparison would prove nothing"
        assert len(set(counts.values())) >= 4, f"the probed people do not differ in access: {counts}"

    async def test_tc_jsim_res_001_full_resync_keeps_ids(self, jira_sim_world: JiraSimWorld) -> None:
        if not jira_sim_world.connector_id:
            pytest.skip("TC-JSIM-ACC-001 did not create the connector")
        before: dict[Any, Any] = {(r["type"], r["ext"]): r["id"] for r in await jira_sim_world.records()}
        await jira_sim_world.sync(full=True)
        after = {(r["type"], r["ext"]): r["id"] for r in await jira_sim_world.records()}
        assert set(after) == set(before), (
            f"a full resync of unchanged Jira changed the records: lost {sorted(set(before) - set(after))[:10]}, "
            f"new {sorted(set(after) - set(before))[:10]}")
        changed = {k for k in before if before[k] != after[k]}
        assert not changed, f"a full resync gave {len(changed)} records new ids: {sorted(changed)[:10]}"
        await jira_sim_world.assert_matches_source("TC-JSIM-RES-001 after a full resync")
