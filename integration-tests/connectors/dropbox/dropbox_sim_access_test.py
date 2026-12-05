# pyright: ignore-file

"""
Dropbox on the simulator – who can open what
============================================

Each test changes who may read something in the simulated Dropbox team, syncs, and checks that every person opens in
PipesHub exactly what the simulator's oracle (Dropbox's sharing rules) says they may read (sim_world.py). The team and
its people are in sim_instances.py.

  TC-DBXSIM-ACL-001  First sync: 18 accounts (the admin as the signed-in account, owners, editors, viewers,
                     viewer_no_comment, traverse, groups only, nested folders inheriting or not, file shares, an
                     archived team folder, suspended, invited, outside, support admin, no access, an email with
                     capitals) open exactly what Dropbox lets them read
  TC-DBXSIM-ACL-002  Shared folder roles changed: traverse to viewer, viewer_no_comment to traverse, viewer to editor
  TC-DBXSIM-ACL-003  A member added to and removed from a group that holds a team folder seat
  TC-DBXSIM-ACL-004  A user and a group added to and removed from a shared folder reach its nested folder too
  TC-DBXSIM-ACL-005  A member suspended reads nothing; reactivated, reads it all again; a suspended member reactivated
  TC-DBXSIM-ACL-006  A member removed from the team reads nothing, their own home included
  TC-DBXSIM-ACL-007  An outside collaborator removed from one shared folder and added to another
  TC-DBXSIM-ACL-008  A nested shared folder stops inheriting; another starts
  TC-DBXSIM-ACL-009  Files shared on their own with a user and a group, and unshared
  TC-DBXSIM-ACL-010  Shared links (team, public, password) created and removed grant no one
  TC-DBXSIM-ACL-011  A team folder archived and another reactivated
  TC-DBXSIM-ACL-012  A member unmounts a shared folder (still a member); an invited member joins
  TC-DBXSIM-ACL-013  A file in the home of a member with no PipesHub account, shared with one who has one (strict xfail)
  TC-DBXSIM-ACL-014  A file and a shared folder with a pending invitee (strict xfail)
"""

import pytest
from connectors.dropbox.sim_instances import base_team
from connectors.dropbox.sim_world import DropboxWorld, long_case, succeeded

# The connector walks the homes of members who have a PipesHub account only (connector.py, run_sync:
# ``users_to_sync`` keeps the emails of get_all_active_users), and Dropbox lists a file shared on its own only in its
# owner's home (list_folder shows no received file shares). So a file shared from the home of a member with no
# account never gets a record, and the people it is shared with never see it.
UNWALKED_HOME = ("a file shared from the home of a member with no PipesHub account is never synced: run_sync walks "
                 "only members with an account (app/connectors/sources/dropbox/connector.py, users_to_sync)")

# ``getattr(invitee, "email", None)`` on the SDK's InviteeInfo union returns its ``email`` constructor (a bound
# classmethod), not the address (that is ``get_email()``), so building the Permission raises. For a file
# (_convert_dropbox_permissions_to_permissions) the whole member list is dropped ("could not be read; stored access
# kept") and the sync ends failed; for a shared folder (shared_folders.folder_grants) the folder's grants are lost.
INVITEE_BREAKS_GRANTS = ("a pending invitee on a file or shared folder breaks its grants: getattr(invitee, 'email') on "
                         "the SDK's InviteeInfo is a method, not the address (app/connectors/sources/dropbox/"
                         "connector.py, _convert_dropbox_permissions_to_permissions; shared_folders.py, folder_grants)")


@pytest.mark.integration
@pytest.mark.dropbox_sim
@pytest.mark.asyncio(loop_scope="session")
class TestDropboxSimAccess:

    async def test_tc_dbxsim_acl_001_first_sync(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team()))
        await w.assert_matches_source("after the first sync")
        assert len(w.probed) >= 15, f"too few people probed: {sorted(w.probed)}"

    @long_case
    async def test_tc_dbxsim_acl_002_shared_folder_roles(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team()))
        w.ops({"op": "folder_add_member", "folder": "carols", "principal": "user:frank", "access": "viewer"},
              {"op": "folder_add_member", "folder": "carols", "principal": "user:erin", "access": "traverse"},
              {"op": "folder_add_member", "folder": "design", "principal": "user:gina", "access": "editor"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after frank became a viewer, erin traverse and gina an editor")
        assert w.last_report["dbxit-frank"]["oracle"] == 1 and w.last_report["dbxit-erin"]["oracle"] == 0, w.last_report

    async def test_tc_dbxsim_acl_003_group_membership(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team()))
        w.ops({"op": "group_add_member", "group": "eng", "member": "ned"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after ned joined Engineering")
        w.ops({"op": "group_remove_member", "group": "eng", "member": "ned"},
              {"op": "group_remove_member", "group": "eng", "member": "carol"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after ned and carol left Engineering")

    @long_case
    async def test_tc_dbxsim_acl_004_shared_folder_members(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team()))
        w.ops({"op": "folder_add_member", "folder": "design", "principal": "group:sales", "access": "viewer"},
              {"op": "folder_add_member", "folder": "design", "principal": "user:ned", "access": "viewer"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after Sales and ned joined Design (and so Inner)")
        w.ops({"op": "folder_remove_member", "folder": "design", "principal": "group:sales"},
              {"op": "folder_remove_member", "folder": "design", "principal": "user:bob"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after Sales and bob left Design")

    async def test_tc_dbxsim_acl_005_member_suspended_and_reactivated(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team()))
        w.ops({"op": "set_member_status", "member": "carol", "status": "suspended"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after carol was suspended")
        w.ops({"op": "set_member_status", "member": "carol", "status": "active"},
              {"op": "set_member_status", "member": "leo", "status": "active"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after carol and leo were reactivated")

    @long_case
    async def test_tc_dbxsim_acl_006_member_removed(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team()))
        w.ops({"op": "set_member_status", "member": "dan", "status": "removed"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after dan was removed from the team")

    @long_case
    async def test_tc_dbxsim_acl_007_outside_collaborator(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team()))
        w.ops({"op": "folder_remove_member", "folder": "design", "principal": "ext:pat"},
              {"op": "folder_add_member", "folder": "carols", "principal": "ext:pat", "access": "viewer"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after pat moved from Design to Carol's")

    @long_case
    async def test_tc_dbxsim_acl_008_nested_inheritance(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team()))
        w.ops({"op": "folder_set_inherit", "folder": "inner", "inherit": False},
              {"op": "folder_set_inherit", "folder": "secret", "inherit": True})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after Inner stopped inheriting Design and Secret started inheriting Projects")

    async def test_tc_dbxsim_acl_009_file_shares(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team()))
        w.ops({"op": "share_file", "item": "spec", "principal": "user:ned", "access": "viewer"},
              {"op": "share_file", "item": "palette", "principal": "group:ops", "access": "viewer"},
              {"op": "share_file", "item": "q3", "principal": "user:olga", "access": "editor"},
              {"op": "unshare_file", "item": "notes", "principal": "user:dan"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after files were shared with ned, Ops and olga, and notes.txt unshared from dan")
        w.ops({"op": "unshare_file", "item": "palette", "principal": "group:ops"},
              {"op": "unshare_file", "item": "notes", "principal": "group:sales"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the group shares were removed")

    @long_case
    async def test_tc_dbxsim_acl_010_shared_links(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team()))
        w.ops({"op": "create_link", "item": "q3", "audience": "team", "holders": ["ned", "kim"]},
              {"op": "create_link", "item": "plans", "audience": "public", "holders": ["frank", "pat"]},
              {"op": "create_link", "item": "draft", "audience": "password", "holders": ["judy"]})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after team, public and password links were created")
        assert w.last_report["dbxit-ned"]["link_only"] >= 1, w.last_report["dbxit-ned"]
        w.ops({"op": "remove_link", "item": "q3"}, {"op": "remove_link", "item": "plans"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after two links were removed")

    @long_case
    async def test_tc_dbxsim_acl_011_team_folder_status(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team()))
        w.ops({"op": "set_team_folder_status", "folder": "handbook", "status": "archived"},
              {"op": "set_team_folder_status", "folder": "archive", "status": "active"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after Handbook was archived and Archive reactivated")
        assert w.last_report["dbxit-kim"]["oracle"] >= 2 and w.last_report["dbxit-judy"]["oracle"] == 0, w.last_report

    @long_case
    async def test_tc_dbxsim_acl_012_unmount_and_join(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        assert succeeded(await w.start(base_team()))
        w.ops({"op": "unmount_folder", "folder": "design", "member": "gina"},
              {"op": "set_member_status", "member": "mia", "status": "active"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after gina unmounted Design and mia joined the team")

    @pytest.mark.xfail(strict=True, reason=UNWALKED_HOME)
    async def test_tc_dbxsim_acl_013_file_shared_from_unwalked_home(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        team = base_team()
        team["items"].append({"key": "rex-file", "in": "home:rex", "name": "rex-notes.txt"})
        team["file_shares"].append({"item": "rex-file", "principal": "user:sam", "access": "viewer"})
        assert succeeded(await w.start(team))
        await w.assert_matches_source("a file of rex's home shared with sam")

    @pytest.mark.xfail(strict=True, reason=INVITEE_BREAKS_GRANTS)
    async def test_tc_dbxsim_acl_014_pending_invitees(self, dropbox_world: DropboxWorld) -> None:
        w = dropbox_world
        team = base_team()
        team["shared_folders"][1]["invitees"] = {"dbxit-invitee@simcorp.example.com": "viewer"}
        team["file_shares"].append({"item": "spec", "invitee": "dbxit-invitee2@simcorp.example.com",
                                    "access": "viewer"})
        team["file_shares"].append({"item": "spec", "principal": "user:ned", "access": "viewer"})
        outcome = await w.start(team)
        await w.assert_matches_source("with an invitee on Carol's and on spec.md")
        assert succeeded(outcome), f"the first sync ended {outcome}"
