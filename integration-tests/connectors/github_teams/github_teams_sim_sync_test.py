# pyright: ignore-file

"""
GitHub Teams on the simulator – what reaches PipesHub, and when
================================================================

  TC-GHSIM-SYNC-001  New, edited, closed and commented issues, a new pull request, and files added, changed and
                     removed arrive on one incremental sync; an edited issue and a changed file keep their records
  TC-GHSIM-SYNC-002  A deleted issue and a merged pull request's deleted branch: the issue's record goes
  TC-GHSIM-SYNC-003  A renamed repository keeps its records and access
  TC-GHSIM-SYNC-004  A deleted repository's records go; restored, they come back
  TC-GHSIM-SYNC-005  Full resync: same record ids, nothing lost, deleted items gone, and issues the incremental sync
                     could not see (Issues turned back on: GitHub does not touch their updated_at) are picked up
  TC-GHSIM-SYNC-006  An archived repository stays readable, archiving and unarchiving change nothing
"""

import pytest

from connectors.github_teams.sim_instances import base_instance
from connectors.github_teams.sim_world import GitHubWorld, succeeded


@pytest.mark.integration
@pytest.mark.github_teams_sim
@pytest.mark.asyncio(loop_scope="session")
class TestGitHubTeamsSimSync:

    async def test_tc_ghsim_sync_001_incremental_changes(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        assert succeeded(await w.start(repos=["widgets", "ops", "vault", "handbook"]))
        before = {ext: r["id"] for ext, r in (await w.by_external_id()).items()}
        w.ops({"op": "add_issue", "repo": "widgets", "key": "new_issue", "title": "Brand new", "user": "alice"},
              {"op": "edit_issue", "issue": "widgets_i1", "title": "widgets issue 1, renamed", "body": "Edited."},
              {"op": "edit_issue", "issue": "ops_i1", "state": "closed"},
              {"op": "comment", "issue": "vault_i1", "body": "A new comment.", "user": "erin"},
              {"op": "add_pull", "repo": "handbook", "key": "hb_p1", "title": "Handbook change",
               "changes": {"docs/new.md": "new\n"}},
              {"op": "commit", "repo": "widgets", "changes": {"src/app.py": "print('v2')\n", "src/added.py": "y = 2\n",
                                                              "docs/guide.md": None}})
        assert succeeded(await w.sync())
        after = await w.by_external_id()
        exp = w.sim.expected()
        widgets = next(r["id"] for r in exp["repos"] if r["key"] == "widgets")
        issue1, app = f"{widgets}/issues/1", f"/{widgets}/blob/src/app.py"
        assert after[issue1]["id"] == before[issue1], "an edited issue must keep its record"
        assert "renamed" in after[issue1]["recordName"], after[issue1]
        assert after[app]["id"] == before[app], "a changed file must keep its record"
        await w.assert_matches_source("after one incremental sync of issue, pull request and file changes")

    async def test_tc_ghsim_sync_002_deleted_issue(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        assert succeeded(await w.start(repos=["widgets"]))
        w.ops({"op": "delete_issue", "issue": "widgets_i2"}, {"op": "merge_pull", "pull": "widgets_p1"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after an issue was deleted and a pull request merged")

    async def test_tc_ghsim_sync_003_renamed_repository(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        assert succeeded(await w.start(repos=["ops"]))
        before = {ext: r["id"] for ext, r in (await w.by_external_id()).items()}
        w.ops({"op": "rename_repo", "repo": "ops", "name": "operations"})
        assert succeeded(await w.sync())
        after = {ext: r["id"] for ext, r in (await w.by_external_id()).items()}
        moved = {ext for ext in before if ext in after and before[ext] != after[ext]}
        assert not moved, f"records of the renamed repository were recreated: {sorted(moved)[:10]}"
        await w.assert_matches_source("after ops was renamed operations")

    async def test_tc_ghsim_sync_004_deleted_and_restored_repository(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        assert succeeded(await w.start(repos=["vault"]))
        w.ops({"op": "delete_repo", "repo": "vault"})
        await w.sync()
        await w.assert_matches_source("after vault was deleted")
        w.ops({"op": "restore_repo", "repo": "vault"})
        await w.sync(full=True)
        await w.assert_matches_source("after vault was restored and a full sync")

    async def test_tc_ghsim_sync_005_full_resync(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        doc = base_instance()
        doc["ops"].append({"op": "set_repo", "repo": "ops", "has_issues": False})
        assert succeeded(await w.start(doc, repos=["ops", "site"]))
        before = {ext: r["id"] for ext, r in (await w.by_external_id()).items()}
        w.ops({"op": "set_repo", "repo": "ops", "has_issues": True},
              {"op": "delete_issue", "issue": "site_i1"})
        await w.sync()
        assert succeeded(await w.sync(full=True))
        after = {ext: r["id"] for ext, r in (await w.by_external_id()).items()}
        changed = {ext for ext in before if ext in after and before[ext] != after[ext]}
        assert not changed, f"a full sync recreated records: {sorted(changed)[:10]}"
        await w.assert_matches_source("after a full sync")

    async def test_tc_ghsim_sync_006_archived_repository(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        assert succeeded(await w.start(repos=["widgets", "old"]))
        w.ops({"op": "set_repo", "repo": "old", "archived": False},
              {"op": "set_repo", "repo": "widgets", "archived": True})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after old was unarchived and widgets archived")
