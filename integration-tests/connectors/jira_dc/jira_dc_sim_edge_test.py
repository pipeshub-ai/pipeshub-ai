# pyright: ignore-file

"""
Jira Data Center on the simulator – faults, paging and the context path
=======================================================================

Each test builds its connector over one or two projects (to keep the syncs short), under one condition the site can
put it in, and then checks parity for every probed person (jdc_sim_world.py).

  TC-JDCSIM-EDGE-001  429s and a 503 on the issue search during a sync: the sync still succeeds and
                      nothing is lost; whatever a failed read kept out arrives with the next sync
  TC-JDCSIM-EDGE-002  Search pages capped at 7 rows whatever the connector asks for (`jira.search.views.default.max`
                      lowered): every issue is still read; comments embedded one per issue (the rest paged)
  TC-JDCSIM-EDGE-003  The site under the context path `/jira` (base URL `http://host/jira`): every request and every
                      attachment download goes under it
  TC-JDCSIM-EDGE-004  A Jira release without /rest/api/2/user/list (10.2): people found through /user/search
"""

from __future__ import annotations

import pytest
from connectors.jira_dc.jdc_sim_world import (
    BASE_SWITCHES,
    CONNECTOR_URL,
    JiraDcSimWorld,
    World,
    list_filter,
    raise_known,
)


def _small_projects(w: JiraDcSimWorld, n: int = 2) -> list[str]:
    """The ``n`` smallest projects with issues and attachments that someone other than the sync account browses."""
    world = World.read(w.sim)
    sizes: dict[str, int] = {}
    for t in world.issues.values():
        sizes[t["project"]] = sizes.get(t["project"], 0) + 1
    shared = [k for k in sorted(sizes, key=lambda k: (sizes[k], k))
              if any(h.get("type") != "user" for h in w.sim.browse_holders(k))
              and any(world.issues[i]["files"] for i in world.project_issues(k))]
    return shared[:n]


async def _fresh(w: JiraDcSimWorld, projects: list[str], *, faults: tuple = (), **kwargs) -> None:
    w.remove()  # also clears the simulator's faults: the test's own are set after it
    if faults:
        w.faults(*faults)
    outcome = await w.start(filters={"project_keys": list_filter("in", projects)},
                            scope=lambda t: t["project"] in projects, **kwargs)
    assert str(outcome).lower() == "succeeded", f"the first sync ended {outcome!r}"


def _rule(path_regex: str, effect: dict, **trigger: int) -> dict:
    return {"match": {"path_regex": path_regex}, "effect": effect, "trigger": trigger}


@pytest.mark.integration
@pytest.mark.jira_dc_sim
@pytest.mark.asyncio(loop_scope="session")
class TestJiraDcSimEdges:

    async def test_tc_jdcsim_edge_001_rate_limits_and_503s(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        projects = _small_projects(w)
        # The first two searches answer 429, the next one 503 (a rule is counted only once the ones before it pass).
        rules = (_rule(r"/rest/api/2/search", {"type": "status", "code": 429}, first_n=2),
                 _rule(r"/rest/api/2/search", {"type": "status", "code": 503}, max_times=1))
        try:
            await _fresh(w, projects, faults=rules)
        finally:
            fired = w.clear_faults()
        assert fired, "no fault fired"
        await w.sync()
        await w.assert_matches_source(f"TC-JDCSIM-EDGE-001 {projects} after {fired} faults")
        raise_known(w)

    async def test_tc_jdcsim_edge_002_short_pages(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        projects = _small_projects(w)
        w.sim.switches(search_max_results=7, embedded_comments=1)
        try:
            await _fresh(w, projects)
            await w.assert_matches_source(f"TC-JDCSIM-EDGE-002 {projects}, search pages of 7")
            world = World.read(w.sim)
            iid = world.project_issues(projects[0])[0]
            w.edit_issue(world.issues[iid]["key"], summary="TC-JDCSIM-EDGE-002 renamed")
            await w.sync()
            await w.assert_matches_source(f"TC-JDCSIM-EDGE-002 {projects}, an incremental sync over short pages")
        finally:
            w.sim.call("DELETE", "/_sim/jiradc/switches")
            w.sim.switches(**BASE_SWITCHES)
        raise_known(w)

    async def test_tc_jdcsim_edge_003_context_path(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        projects = _small_projects(w)
        w.sim.switches(context_path="/jira")
        try:
            assert w.sim.http.get(f"{w.sim.base_url}/rest/api/2/serverInfo").status_code == 404, \
                "the simulator still serves the REST API outside the context path: the test would prove nothing"
            await _fresh(w, projects, base_url=f"{CONNECTOR_URL}/jira")
            await w.assert_matches_source(f"TC-JDCSIM-EDGE-003 {projects} under /jira")
            unmodeled = w.sim.call("GET", "/_sim/jiradc/unmodeled")["unmodeled"]
            assert not unmodeled, f"the connector called what the simulator does not serve: {unmodeled[:5]}"
        finally:
            w.sim.switches(context_path="")
        raise_known(w)

    async def test_tc_jdcsim_edge_004_no_user_list(self, jira_dc_sim_world: JiraDcSimWorld) -> None:
        w = jira_dc_sim_world
        projects = _small_projects(w)
        w.sim.switches(version="10.2.1")
        try:
            w.sim.jira("GET", "/rest/api/2/user/list", ok=(404,))  # as 10.2 answers it
            await _fresh(w, projects)
            await w.assert_matches_source(f"TC-JDCSIM-EDGE-004 {projects}, Jira 10.2 (no /user/list)")
        finally:
            w.sim.call("DELETE", "/_sim/jiradc/switches")
            w.sim.switches(**BASE_SWITCHES)
        raise_known(w)
