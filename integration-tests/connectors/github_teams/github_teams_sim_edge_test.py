# pyright: ignore-file

"""
GitHub Teams on the simulator – faults, limits and odd shapes
=============================================================

Cases taken from the simulator's harness scenarios (connectors-simulator harness/github/scenarios.py), run through
the deployed product.

  TC-GHSIM-EDGE-001  Two 503s on the issue listing: the sync retries and loses nothing
  TC-GHSIM-EDGE-002  A listing that keeps failing: the sync does not succeed and removes nothing; the next one heals
  TC-GHSIM-EDGE-003  A secondary rate limit (403 with retry-after) on the member listing is waited out
  TC-GHSIM-EDGE-004  More issues than one page, with unicode, quotes and slashes in their titles
  TC-GHSIM-EDGE-005  A renamed account (new login, same id and e-mail) keeps its access
  TC-GHSIM-EDGE-006  A revoked token: the sync fails and every record and grant stays
"""

import pytest

from connectors.github_teams.sim_instances import ORG, TOKEN, base_instance
from connectors.github_teams.sim_world import GitHubWorld, fault, succeeded


@pytest.mark.integration
@pytest.mark.github_teams_sim
@pytest.mark.asyncio(loop_scope="session")
class TestGitHubTeamsSimEdges:

    async def test_tc_ghsim_edge_001_transient_5xx(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        await w.start(repos=["widgets"], enable=False)
        w.faults(fault(rf"^/repos/{ORG}/widgets/issues$", 503, max_times=2))
        assert succeeded(await w.enable())
        w.clear_faults()
        await w.assert_matches_source("after a sync that met two 503s")

    async def test_tc_ghsim_edge_002_failed_listing_removes_nothing(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        assert succeeded(await w.start(repos=["widgets"]))
        w.ops({"op": "add_issue", "repo": "widgets", "key": "extra", "title": "Extra", "user": "alice"})
        before = sorted(await w.by_external_id())
        w.faults(fault(rf"^/repos/{ORG}/widgets/issues$", 502), fault(r"^/graphql$", 502, method="POST"))
        assert not succeeded(await w.sync()), "a sync whose issue listing failed must not report success"
        assert sorted(await w.by_external_id()) == before, "a failed listing removed records"
        w.clear_faults()
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a clean sync")

    async def test_tc_ghsim_edge_003_secondary_rate_limit(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        await w.start(repos=["widgets", "vault"], enable=False)
        w.ops({"op": "secondary_limit", "path_regex": rf"^/orgs/{ORG}/members", "times": 2, "retry_after": 2})
        assert succeeded(await w.enable())
        await w.assert_matches_source("after a sync that met a secondary rate limit")

    async def test_tc_ghsim_edge_004_many_issues_odd_titles(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        titles = ["  leading and trailing  ", "Ünïcödé 日本語 🚀", 'He said "quotes"', "a/b\\c slashes"]
        doc = base_instance()
        doc["ops"] += [{"op": "add_issue", "repo": "ops", "title": f"{titles[n % len(titles)]} {n}"} for n in range(130)]
        assert succeeded(await w.start(doc, repos=["ops"]))
        await w.assert_matches_source("after a first sync of 131 issues in ops")

    async def test_tc_ghsim_edge_005_renamed_account(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        assert succeeded(await w.start(repos=["widgets", "vault"]))
        w.ops({"op": "set_user", "user": "erin", "login": "ghit-erin-renamed"},
              {"op": "set_user", "user": "olga", "login": "ghit-olga-renamed"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after Erin and Olga renamed their accounts")

    async def test_tc_ghsim_edge_006_revoked_token(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        assert succeeded(await w.start(repos=["widgets"]))
        before = sorted(await w.by_external_id())
        w.ops({"op": "revoke_token", "value": TOKEN})
        assert not succeeded(await w.sync()), "a sync with a revoked token must not report success"
        assert sorted(await w.by_external_id()) == before, "a revoked token removed records"
        await w.assert_matches_source("with a revoked token", check_missing=False)
