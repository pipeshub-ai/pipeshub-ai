# pyright: ignore-file

"""Jira Cloud against the simulator: the sync filters decide which issues exist, and changing them removes and
adds issues for everyone (parity as in ``jira_sim_world.py``); the indexing filter leaves issues unindexed.

  TC-JSIM-FIL-001  project keys: one project, then two (the second is added), then only the second (the first is
                   served to nobody)
  TC-JSIM-FIL-002  created date: only issues created after a cut, then only those created before it
  TC-JSIM-FIL-003  modified date: only issues updated after a cut
  TC-JSIM-IDX-001  issue indexing off: issues are synced but not indexed, attachments are indexed
"""

from __future__ import annotations

import pytest

from connectors.jira.jira_sim_world import JiraSimWorld, World, date_filter, pick_projects

pytestmark = [pytest.mark.integration, pytest.mark.jira_sim, pytest.mark.asyncio(loop_scope="session")]

MINUTE_MS = 60_000


def _cut(times: list[int]) -> int:
    """A minute boundary with issues on both sides and none within a minute of it (JQL dates are minutes), as near
    the middle as the gaps allow."""
    times = sorted(times)
    middle = len(times) // 2
    for i in sorted(range(len(times) - 1), key=lambda i: abs(i - middle)):
        a, b = times[i], times[i + 1]
        cut = (a // MINUTE_MS + 2) * MINUTE_MS
        if b - cut > MINUTE_MS:
            return cut
    pytest.skip("no minute separates the project's issues")


class TestJiraSimFilters:
    async def test_tc_jsim_fil_001_project_keys(self, jira_sim_world: JiraSimWorld) -> None:
        w = jira_sim_world
        projects = pick_projects(w.sim, ("group", "role"))
        if len(projects) < 2:
            pytest.skip(f"the site lacks a group or a role project: {projects}")
        first, second = projects["group"], projects["role"]
        await w.start([first])
        await w.assert_matches_source(f"TC-JSIM-FIL-001 only {first}")
        await w.set_filters([first, second])
        await w.assert_matches_source(f"TC-JSIM-FIL-001 {first} and {second}")
        await w.set_filters([second])
        await w.assert_matches_source(f"TC-JSIM-FIL-001 only {second}")

    async def test_tc_jsim_fil_002_created_date(self, jira_sim_world: JiraSimWorld) -> None:
        w = jira_sim_world
        if not w.connector_id:
            pytest.skip("TC-JSIM-FIL-001 did not create the connector")
        project = sorted(w.scope_keys)[0]
        issues = [t for t in World.read(w.sim).issues.values() if t["project"] == project]
        cut = _cut([t["created_ms"] for t in issues])
        await w.set_filters([project], filters={"created": date_filter(after=cut)},
                            in_scope=lambda t: t["created_ms"] >= cut)
        await w.assert_matches_source(f"TC-JSIM-FIL-002 {project} created after {cut}")
        await w.set_filters([project], filters={"created": date_filter(before=cut)},
                            in_scope=lambda t: t["created_ms"] <= cut)
        await w.assert_matches_source(f"TC-JSIM-FIL-002 {project} created before {cut}")

    async def test_tc_jsim_fil_003_modified_date(self, jira_sim_world: JiraSimWorld) -> None:
        w = jira_sim_world
        if not w.connector_id:
            pytest.skip("TC-JSIM-FIL-001 did not create the connector")
        project = sorted(w.scope_keys)[0]
        issues = [t for t in World.read(w.sim).issues.values() if t["project"] == project]
        cut = _cut([t["updated_ms"] for t in issues])
        await w.set_filters([project], filters={"modified": date_filter(after=cut)},
                            in_scope=lambda t: t["updated_ms"] >= cut)
        await w.assert_matches_source(f"TC-JSIM-FIL-003 {project} updated after {cut}")

    async def test_tc_jsim_idx_001_issue_indexing_off(self, jira_sim_world: JiraSimWorld) -> None:
        w = jira_sim_world
        if not w.connector_id:
            pytest.skip("TC-JSIM-FIL-001 did not create the connector")
        project = sorted(w.scope_keys)[0]
        off = {"values": {"issues": {"operator": "is", "type": "boolean", "value": False}}}
        await w.set_filters([project], indexing=off)
        await w.assert_matches_source(f"TC-JSIM-IDX-001 {project} with issue indexing off")
        records = await w.records()
        tickets = [r for r in records if r["type"] == "TICKET"]
        files = [r for r in records if r["type"] == "FILE"]
        assert tickets, "no issue was synced"
        indexed = [r["name"] for r in tickets if r["indexing"] != "AUTO_INDEX_OFF"]
        assert not indexed, f"{len(indexed)} issues are queued for indexing with issue indexing off: {indexed[:5]}"
        if files:
            assert any(r["indexing"] != "AUTO_INDEX_OFF" for r in files), "attachments were left unindexed too"
