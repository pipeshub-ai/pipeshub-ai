# pyright: ignore-file

"""
GitHub Teams on the simulator – sync filters and indexing settings
==================================================================

  TC-GHSIM-FILT-001  Another repository selected (a connector syncs one): the first one's records go for everyone,
                     the new one's arrive; selected back, they return
  TC-GHSIM-FILT-002  Branch filter: a repository's files are the chosen branch's
  TC-GHSIM-FILT-003  Exclude paths: files under an excluded folder are not synced, and go when the folder is excluded
                     after a sync
  TC-GHSIM-FILT-004  "Updated since": issues and pull requests last updated before the date are not synced
  TC-GHSIM-IDX-001   Indexing settings: issues off, pull requests on: issue records are synced but not indexed
  TC-GHSIM-IDX-002   Manual indexing: every record is synced unindexed, and one indexes when asked

Not covered: the organisation filter, which only narrows the people the connector reads (a connector syncs the one
repository its required repository filter names).
"""

import pytest

from connectors.github_teams.sim_world import GitHubWorld, succeeded

AUTO_INDEX_OFF = "AUTO_INDEX_OFF"


def _kind(external_id: str) -> str:
    rest = external_id.lstrip("/").partition("/")[2]
    return rest.partition("/")[0]


@pytest.mark.integration
@pytest.mark.github_teams_sim
@pytest.mark.asyncio(loop_scope="session")
class TestGitHubTeamsSimFilters:

    async def test_tc_ghsim_filt_001_repository_filter(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        assert succeeded(await w.start(repos=["widgets"]))
        await w.assert_matches_source("with widgets selected")
        assert succeeded(await w.reconfigure(select="ops"))
        await w.assert_matches_source("after ops was selected instead")
        assert succeeded(await w.reconfigure(select="widgets"))
        await w.assert_matches_source("after widgets was selected again")

    async def test_tc_ghsim_filt_002_branch(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        assert succeeded(await w.start(repos=["widgets"]))
        assert succeeded(await w.reconfigure(branch="release"))
        await w.assert_matches_source("on the release branch")
        exp = w.sim.expected()
        widgets = next(r["id"] for r in exp["repos"] if r["key"] == "widgets")
        assert f"/{widgets}/blob/src/release.py" in await w.by_external_id()

    async def test_tc_ghsim_filt_003_exclude_paths(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        assert succeeded(await w.start(repos=["widgets"]))
        assert any("/blob/docs/" in ext for ext in await w.by_external_id())
        assert succeeded(await w.reconfigure(exclude=["docs/"]))
        await w.assert_matches_source("after docs/ was excluded")
        assert not any("/blob/docs/" in ext for ext in await w.by_external_id())

    async def test_tc_ghsim_filt_004_updated_since(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        await w.start(repos=["widgets", "vault", "ops"], enable=False)
        w.ops({"op": "advance", "seconds": 7 * 24 * 3600})
        cutoff = w.sim.expected()["now"]
        w.ops({"op": "advance", "seconds": 3600},
              {"op": "add_issue", "repo": "widgets", "key": "late", "title": "After the cutoff", "user": "alice"},
              {"op": "edit_issue", "issue": "vault_i1", "title": "vault issue 1, touched after the cutoff"})
        assert succeeded(await w.reconfigure(since=cutoff))
        names = {r["recordName"] for r in await w.records()}
        assert any("After the cutoff" in n for n in names) and any("touched after" in n for n in names), names
        assert not any("ops issue 1" in n for n in names), names
        await w.assert_matches_source("with issues updated since the cutoff")

    async def test_tc_ghsim_idx_001_indexing_settings(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        assert succeeded(await w.start(repos=["widgets"], indexing={"issues": False, "merge_requests": True}))
        records = await w.by_external_id()
        issues = {ext: r["indexingStatus"] for ext, r in records.items() if _kind(ext) == "issues"}
        pulls = {ext: r["indexingStatus"] for ext, r in records.items() if _kind(ext) == "pull"}
        assert issues and all(s == AUTO_INDEX_OFF for s in issues.values()), issues
        assert pulls and not any(s == AUTO_INDEX_OFF for s in pulls.values()), pulls
        await w.assert_matches_source("with issue indexing off")

    async def test_tc_ghsim_idx_002_manual_indexing(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        assert succeeded(await w.start(repos=["widgets"], indexing={"enable_manual_sync": True}))
        records = await w.by_external_id()
        assert records and all(r["indexingStatus"] == AUTO_INDEX_OFF for r in records.values()), \
            {ext: r["indexingStatus"] for ext, r in records.items()}
        target = next(r for ext, r in records.items() if _kind(ext) == "issues")
        w.client.reindex_record(target["id"])
        await w.assert_matches_source("with manual indexing")
        status = (await w.by_external_id())[target["externalRecordId"]]["indexingStatus"]
        assert status != AUTO_INDEX_OFF, f"the record asked to index is still {status}"
