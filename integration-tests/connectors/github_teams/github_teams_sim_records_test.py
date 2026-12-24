# pyright: ignore-file

"""
GitHub Teams on the simulator: the records themselves
=====================================================

The other files compare who may read what. These cases compare what is stored: ``GitHubExpected`` builds each record from
GitHub's own JSON, as the live suite does, and the graph must hold it field by field and edge by edge.

  TC-GHSIM-REC-001  Issues open, done and dropped, with labels, two assignees, a reporter and a sub-issue [B]
  TC-GHSIM-REC-002  Pull requests open, merged and closed without merging [B]
  TC-GHSIM-REC-003  Code files, one with no extension, and every folder, each under its parent folder [B]
  TC-GHSIM-REC-004  The organisation, the repository and its three groups are one tree with one link to the app; only the
                    repository's group carries grants, and nothing inherits from the organisation's [B, E]
  TC-GHSIM-REC-005  A colleague with no GitHub account is refused an issue of a private and of a public repository by the
                    record route itself, and is not shown the connector [E]
"""

import pytest
from app.config.constants.arangodb import CollectionNames
from app.models.entities import Record

from connectors.github_teams.github_expected import (
    CODE_SKIP,
    GROUP_SKIP,
    RECORD_SKIP,
    TICKET_SKIP,
    GitHubExpected,
)
from connectors.github_teams.sim_instances import acme
from connectors.github_teams.sim_world import GithubWorld, succeeded
from helper.record_access import record_access_status_as_admin, wait_for_record_access
from helper.second_user import SecondUser
from validation.graph_entity_validator import (
    assert_graph_entity_matches,
    assert_graph_entity_with_edges,
)

ISSUES = [
    {"op": "add_issue", "repo": "widgets", "title": "Epic", "user": "bob", "labels": ["bug", "infra"],
     "assignees": ["alice", "olga"], "key": "epic"},
    {"op": "add_issue", "repo": "widgets", "title": "Task", "parent": "epic"},
    {"op": "add_issue", "repo": "widgets", "title": "Done", "key": "done"},
    {"op": "edit_issue", "issue": "done", "state": "closed", "state_reason": "completed"},
    {"op": "add_issue", "repo": "widgets", "title": "Dropped", "key": "dropped"},
    {"op": "edit_issue", "issue": "dropped", "state": "closed", "state_reason": "not_planned"},
]
PULLS = [
    {"op": "add_pull", "repo": "widgets", "title": "Open", "user": "alice", "labels": ["bug"], "assignees": ["bob"]},
    {"op": "add_pull", "repo": "widgets", "title": "Merged", "key": "merged"}, {"op": "merge_pull", "pull": "merged"},
    {"op": "add_pull", "repo": "widgets", "title": "Closed", "key": "closed"},
    {"op": "edit_pull", "pull": "closed", "state": "closed"},
]
CHILD_GROUPS = ("work-items", "pull-requests", "code-repository")


@pytest.mark.integration
@pytest.mark.github_teams_sim
@pytest.mark.asyncio(loop_scope="session")
class TestGithubSimRecords:

    async def _assert_stored(self, w: GithubWorld, expected: Record, entity: str, skip: frozenset[str]) -> Record:
        """The graph holds ``expected`` with its edges; returns the stored record."""
        actual = await w.graph.get_typed_record_by_external_id(w.connector_id, expected.external_record_id)
        assert actual is not None, f"no record of {expected.external_record_id}"
        await assert_graph_entity_with_edges(
            expected, actual, entity=entity, connector_id=w.connector_id, graph_provider=w.graph, skip_compare=skip)
        return actual

    async def test_tc_ghsim_rec_001_issue_fields(self, github_world: GithubWorld) -> None:
        w = github_world
        assert succeeded(await w.start(acme(), ops=ISSUES))
        rid, status = w.repo_id(), {}
        for issue in w.sim.api("/repos/acme/widgets/issues?state=all"):
            expected = GitHubExpected.ticket_record(
                issue, connector_id=w.connector_id, repo_id=rid, emails=w.emails(),
                parent_external_record_id=f"{rid}/issues/1" if issue["title"] == "Task" else None)
            stored = await self._assert_stored(w, expected, "ticket_record", TICKET_SKIP)
            status[stored.record_name] = getattr(stored.status, "value", stored.status)
        assert status == {"Epic": "OPEN", "Task": "OPEN", "Done": "DONE", "Dropped": "CANCELLED"}
        for edge, people in (("ASSIGNED_TO", 2), ("REPORTED_BY", 1)):
            targets = await w.graph.get_record_outgoing_entity_relations(w.connector_id, f"{rid}/issues/1", edge)
            assert len(targets) == len(set(targets)) == people, f"{edge}: {targets}"

    async def test_tc_ghsim_rec_002_pull_request_fields(self, github_world: GithubWorld) -> None:
        w = github_world
        assert succeeded(await w.start(acme(), ops=PULLS))
        status = {}
        for pull in w.sim.api("/repos/acme/widgets/pulls?state=all"):
            expected = GitHubExpected.pull_request_record(
                pull, connector_id=w.connector_id, repo_id=w.repo_id(), emails=w.emails())
            stored = await self._assert_stored(w, expected, "pull_request_record", RECORD_SKIP)
            status[stored.record_name] = stored.status
        assert status == {"Open": "OPEN", "Merged": "DONE", "Closed": "CANCELLED"}

    async def test_tc_ghsim_rec_003_code_files_and_folders(self, github_world: GithubWorld) -> None:
        w = github_world
        files = {"docs/a/b/deep.txt": "deep\n", "Makefile": "all:\n"}
        assert succeeded(await w.start(acme(), ops=[{"op": "commit", "repo": "widgets", "changes": files}]))
        repo = w.sim.api("/repos/acme/widgets")
        head = w.sim.api("/repos/acme/widgets/branches/main")["commit"]["sha"]
        tree = {e["path"]: e for e in w.sim.api("/repos/acme/widgets/git/trees/main?recursive=1")["tree"]}
        for path in files:
            expected = GitHubExpected.code_file_record(
                repo=repo, path=path, sha=tree[path]["sha"], size=tree[path]["size"], commit_sha=head,
                connector_id=w.connector_id)
            # reason: indexing says there why it leaves a file with no known type alone.
            await self._assert_stored(w, expected, "code_file_record", CODE_SKIP | {"reason"})
        folders = {path for path, e in tree.items() if e["type"] == "tree"}
        assert folders == {"docs", "docs/a", "docs/a/b", "src"}, folders
        for path, entry in tree.items():
            ext = f"/{repo['id']}/{entry['type']}/{path}"
            parent = await w.graph.get_record_parent_external_id(w.connector_id, ext)
            above = path.rpartition("/")[0]
            assert (parent or None) == (f"/{repo['id']}/tree/{above}" if above else None), f"{path} is under {parent}"
            if path in folders:
                folder = await w.graph.get_typed_record_by_external_id(w.connector_id, ext)
                assert folder is not None and folder.is_file is False, f"{path} is not stored as a folder"

    async def test_tc_ghsim_rec_004_one_group_tree(self, github_world: GithubWorld) -> None:
        w = github_world
        assert succeeded(await w.start(acme()))
        repo, cid = w.sim.api("/repos/acme/widgets"), w.connector_id
        expected = {
            "org": GitHubExpected.org_record_group(org_login="acme", org_id=repo["owner"]["id"], connector_id=cid),
            "repo": GitHubExpected.repo_record_group(repo, connector_id=cid),
            **{k: GitHubExpected.child_record_group(repo, kind=k, connector_id=cid) for k in CHILD_GROUPS},
        }
        stored = {}
        for name, group in expected.items():
            stored[name] = await w.graph.get_record_group_by_external_id(cid, group.external_group_id)
            assert stored[name] is not None, f"no {name} group"
            assert_graph_entity_matches(group, stored[name], entity="record_group", skip_compare=GROUP_SKIP)

        async def edges(child: str, parent: str, kind: CollectionNames) -> int:
            return len(await w.graph.find_edges_between(
                CollectionNames.RECORD_GROUPS.value, stored[child].id, CollectionNames.RECORD_GROUPS.value, stored[parent].id,
                kind.value) or [])

        # A second link to the app, or one on another group, makes the connector's counts read zero.
        assert await w.graph.count_app_record_group_edges(cid) == 1
        assert len(await w.graph.find_edges_between(
            CollectionNames.RECORD_GROUPS.value, stored["org"].id, CollectionNames.APPS.value, cid,
            CollectionNames.BELONGS_TO.value) or []) == 1, "the app's one link is not on the organisation's group"
        assert await edges("repo", "org", CollectionNames.BELONGS_TO) == 1
        assert await edges("repo", "org", CollectionNames.INHERIT_PERMISSIONS) == 0, \
            "the organisation's group holds every repository's grants: inheriting it leaks them"
        # The owner, the team's member and the outside collaborator.
        assert await w.graph.count_permission_edges_to_record_groups(cid, str(repo["id"])) == 3
        for kind in CHILD_GROUPS:
            assert await edges(kind, "repo", CollectionNames.BELONGS_TO) == 1, kind
            assert await edges(kind, "repo", CollectionNames.INHERIT_PERMISSIONS) == 1, kind
            assert await w.graph.count_permission_edges_to_record_groups(cid, f"{repo['id']}-{kind}") == 0, kind

    async def test_tc_ghsim_rec_005_colleague_without_an_account(
        self, github_world: GithubWorld, second_user: SecondUser,
    ) -> None:
        w = github_world
        assert succeeded(await w.start(acme(), ops=ISSUES[:1]))
        record = await w.record_for(f"{w.repo_id()}/issues/1")
        assert record_access_status_as_admin(w.client, record["id"]) == 200, "nobody can open the issue: a refusal proves nothing"
        for visibility in ("private", "public"):
            w.ops({"op": "set_repo", "repo": "widgets", "visibility": visibility})
            assert succeeded(await w.sync())
            wait_for_record_access(second_user, record["id"], expect_access=False,
                                   description=f"an issue of a {visibility} repository, with no GitHub account")
            listed = second_user.get("/api/v1/connectors/?scope=team&limit=200&page=1")
            assert listed.status_code == 200 and w.connector_id not in listed.text, f"{visibility}: the connector is listed"
