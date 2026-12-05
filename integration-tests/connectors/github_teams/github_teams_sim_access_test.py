# pyright: ignore-file

"""
GitHub Teams on the simulator – who can open what
=================================================

Each test changes who may read something in the simulated GitHub organisation, syncs, and checks that every person
opens in PipesHub exactly what the simulator's oracle (GitHub's documented permission rules) says their account may
read (sim_world.py). Seventeen PipesHub people are probed: the connector's creator, the sync account, a second owner,
members reaching repositories through a team, a child team, two teams, a direct grant and the security manager role,
a member with only the organisation's access, two accounts behind one address, an outside collaborator with a public
e-mail and one without, a person with a pending invitation, one outside the organisation, one with no GitHub account,
and the address one account moves to.

  TC-GHSIM-ACL-001  First sync: private, internal, public and archived repositories, every way of access
  TC-GHSIM-ACL-002  Team membership granted and revoked, a child team moved under another parent
  TC-GHSIM-ACL-003  A direct grant added, an outside collaborator removed, a member removed from the organisation
  TC-GHSIM-ACL-004  The organisation's base permission raised to read, then back to none
  TC-GHSIM-ACL-005  Visibility changes: private to internal, internal to private, public to private
  TC-GHSIM-ACL-006  A pending invitation accepted (the person becomes a member)
  TC-GHSIM-ACL-007  The security manager role removed
  TC-GHSIM-ACL-008  An account's e-mail changes under the same GitHub id [KNOWN BUG: the connector keeps the first
                    e-mail it learned for an id, github_teams/users.py `_resolve_cached_users`]
  TC-GHSIM-ACL-009  Two GitHub accounts behind one address, each with its own grants, over several syncs [KNOWN BUG:
                    PipesHub keeps one GitHub id per person and connector, and the two ids take turns]
"""

import pytest

from connectors.github_teams.sim_instances import (
    DUP_GRANT,
    ID_BASE,
    base_instance,
    email,
)
from connectors.github_teams.sim_world import GitHubWorld, succeeded

ORG_REF = "org"


@pytest.mark.integration
@pytest.mark.github_teams_sim
@pytest.mark.asyncio(loop_scope="session")
class TestGitHubTeamsSimAccess:

    async def test_tc_ghsim_acl_001_first_sync(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        doc = base_instance()
        doc["ops"].append(DUP_GRANT)
        assert succeeded(await w.start(doc))
        await w.assert_matches_source("after the first sync")

    async def test_tc_ghsim_acl_002_team_changes(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        assert succeeded(await w.start(repos=["widgets", "ops", "old"]))
        w.ops({"op": "set_team_member", "team": "core", "user": "carol"},
              {"op": "set_team_member", "team": "core", "user": "gina", "member": False},
              {"op": "set_team_parent", "team": "mobile", "parent": "ops_team"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after Carol joined core, Gina left it and mobile moved under ops")

    async def test_tc_ghsim_acl_003_direct_grants(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        assert succeeded(await w.start(repos=["widgets", "ops", "handbook"]))
        w.ops({"op": "set_collaborator", "repo": "ops", "user": "frank", "role": "triage"},
              {"op": "set_collaborator", "repo": "widgets", "user": "olga", "role": None},
              {"op": "set_member", "org": ORG_REF, "user": "bob", "role": None})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after Frank got triage on ops, Olga lost widgets and Bob left the org")

    async def test_tc_ghsim_acl_004_base_permission(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        assert succeeded(await w.start(repos=["widgets", "ops", "vault"]))
        w.ops({"op": "set_base_permission", "org": ORG_REF, "role": "read"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the base permission became read")
        w.ops({"op": "set_base_permission", "org": ORG_REF, "role": None})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the base permission went back to none")

    async def test_tc_ghsim_acl_005_visibility(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        assert succeeded(await w.start(repos=["ops", "handbook", "site"]))
        w.ops({"op": "set_repo", "repo": "ops", "visibility": "internal"},
              {"op": "set_repo", "repo": "handbook", "visibility": "private"},
              {"op": "set_repo", "repo": "site", "visibility": "private"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after ops became internal, handbook and site private")

    async def test_tc_ghsim_acl_006_invitation_accepted(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        # Pam has a public e-mail only; once she is a member the connector learns it from her profile.
        assert succeeded(await w.start(repos=["ops", "handbook"]))
        w.ops({"op": "invite_member", "org": ORG_REF, "user": "pam", "role": None},
              {"op": "set_member", "org": ORG_REF, "user": "pam", "role": "member"},
              {"op": "set_team_member", "team": "ops_team", "user": "pam"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after Pam accepted her invitation and joined the ops team")

    async def test_tc_ghsim_acl_007_security_manager_removed(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        assert succeeded(await w.start(repos=["widgets", "vault"]))
        w.ops({"op": "set_org_role", "org": ORG_REF, "user": "sam", "role": None})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after Sam stopped being a security manager")

    @pytest.mark.xfail(strict=True, reason=(
        "KNOWN BUG: the connector resolves a GitHub id to the e-mail its AppUser was saved with before asking "
        "GitHub again (github_teams/users.py, phase A `_resolve_cached_users`), and later phases only fill ids "
        "phase A left unresolved. An account whose verified-domain or profile e-mail changes keeps granting its "
        "repositories to the old address (LEAK) and never to the new one (DENIED)."))
    async def test_tc_ghsim_acl_008_email_changes_under_the_same_id(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        # Ids of their own: the address an id moves to must not meet what another test taught PipesHub.
        assert succeeded(await w.start(base_instance(id_base=ID_BASE + 100_000), repos=["widgets", "handbook"]))
        await w.assert_matches_source("before the e-mail change")
        w.ops({"op": "set_user", "user": "alice", "corporate_email": email("alice2")})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after Alice's verified-domain e-mail changed")

    @pytest.mark.xfail(strict=True, reason=(
        "KNOWN BUG: two GitHub accounts with one e-mail become one PipesHub user with one USER_APP_RELATION per "
        "connector, whose sourceUserId each sync overwrites with whichever account was persisted last "
        "(github_teams/users.py `_persist_app_users`; the relation upsert in the graph providers). Phase A "
        "(`_resolve_cached_users`) resolves the cached id first, so the other id is written last and the two take "
        "turns. A grant is resolved by `get_user_by_source_id` (github_teams/projects.py `_create_user_permission`), "
        "so on every other sync the grants of the account the relation does not hold reach nobody (DENIED)."))
    async def test_tc_ghsim_acl_009_two_accounts_one_address(self, github_teams_world: GitHubWorld) -> None:
        w = github_teams_world
        doc = base_instance()
        doc["ops"].append(DUP_GRANT)
        assert succeeded(await w.start(doc, repos=["vault"]))
        await w.assert_matches_source("after the first sync")
        for n in (2, 3):
            assert succeeded(await w.sync())
            await w.assert_matches_source(f"after sync {n}")
