# pyright: ignore-file

"""
Box on the simulator – who can open what
=========================================

Each test changes who may read something in the simulated Box enterprise, syncs, and checks that every person opens
in PipesHub exactly what the simulator's oracle (Box's own access rules) says they may read (sim_world.py). The
enterprise and its people are in sim_instances.py.

  TC-BOXSIM-ACL-001  First sync: 17 accounts (owners, user and group collaborators of every role, inherited
                     folder grants, access-only, pending, uploader-only, links, inactive, view-only, admin,
                     external, no access, a login with capitals) open exactly what Box lets them read
  TC-BOXSIM-ACL-002  A collaborator's role changed (co-owner -> uploader -> editor) on a folder
  TC-BOXSIM-ACL-003  A user added to and removed from a group that holds a folder collaboration
  TC-BOXSIM-ACL-004  A group collaboration added on and removed from a folder reaches everything below it
  TC-BOXSIM-ACL-005  A user deactivated reads nothing; reactivated, reads what they read before
  TC-BOXSIM-ACL-006  A user deleted from Box reads nothing
  TC-BOXSIM-ACL-007  An owner set inactive: Box hides their content from collaborators; reactivated, it is back
  TC-BOXSIM-ACL-008  A pending invite accepted, an access-only invite and a view-only status
  TC-BOXSIM-ACL-009  Shared links (open, company, collaborators-only) added, changed and removed grant no one
  TC-BOXSIM-ACL-010  An external collaborator (another enterprise's account) reads what they are invited to
  TC-BOXSIM-ACL-011  An inactive owner's hidden content made available to existing collaborators again
"""

import pytest
from connectors.box.sim_instances import base_enterprise
from connectors.box.sim_world import BoxWorld, succeeded

# The connector maps collaborators through the enterprise's managed user list (``_list_box_users`` asks Box for
# ``user_type='managed'``), so a collaborator from another enterprise never gets a grant.
EXTERNAL_DENIED = ("an external collaborator gets no grant: the connector links collaborators through the managed "
                   "user list (app/connectors/sources/box/connector.py, _list_box_users)")


# Once an inactive owner's content is hidden, the connector takes its grants off and gives them back only when the
# owner is linked again (_withhold_hidden_content, _restore_newly_linked). The admin's "keep this user's content
# available to existing collaborators" changes the flag the connector reads, with an EDIT_USER event only, and the
# owner stays inactive, so the grants never come back.
KEPT_AVAILABLE = ("content of an inactive owner made available to collaborators again stays withheld: the grants taken "
                  "off come back only when the owner is linked again (app/connectors/sources/box/connector.py, "
                  "_withhold_hidden_content and _restore_newly_linked)")


def is_external_denial(problem: dict) -> bool:
    return problem["type"] == "DENIED" and problem.get("user", "").startswith("boxit-pat@")


@pytest.mark.integration
@pytest.mark.box_sim
@pytest.mark.asyncio(loop_scope="session")
class TestBoxSimAccess:

    async def test_tc_boxsim_acl_001_first_sync(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        await w.assert_matches_source("after the first sync", allow=is_external_denial)
        assert len(w.probed) >= 15, f"too few people probed: {sorted(w.probed)}"

    async def test_tc_boxsim_acl_002_role_changes(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        w.ops({"op": "set_role", "collab": "c-sub-gina", "role": "uploader"})
        await w.sync()
        await w.assert_matches_source("after Gina became an uploader on Sub", allow=is_external_denial)
        assert w.last_report["boxit-gina"]["oracle"] == 0, w.last_report["boxit-gina"]
        w.ops({"op": "set_role", "collab": "c-sub-gina", "role": "editor"})
        await w.sync()
        await w.assert_matches_source("after Gina became an editor on Sub", allow=is_external_denial)
        assert w.last_report["boxit-gina"]["oracle"] == 2, w.last_report["boxit-gina"]

    async def test_tc_boxsim_acl_003_group_membership(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        w.ops({"op": "add_member", "group": "eng", "user": "ned"})
        await w.sync()
        await w.assert_matches_source("after Ned joined Engineering", allow=is_external_denial)
        w.ops({"op": "remove_member", "group": "eng", "user": "ned"},
              {"op": "remove_member", "group": "eng", "user": "carol"})
        await w.sync()
        await w.assert_matches_source("after Ned and Carol left Engineering", allow=is_external_denial)

    async def test_tc_boxsim_acl_004_group_collaboration_on_folder(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        w.ops({"op": "collaborate", "key": "c-mine-sales", "item": "mine", "who": "group:sales", "role": "viewer"})
        await w.sync()
        await w.assert_matches_source("after Sales was invited to Bob's (and so to Nested)", allow=is_external_denial)
        w.ops({"op": "uncollaborate", "collab": "c-mine-sales"}, {"op": "uncollaborate", "collab": "c-docs-eng"})
        await w.sync()
        await w.assert_matches_source("after Sales left Bob's and Engineering left Docs", allow=is_external_denial)

    async def test_tc_boxsim_acl_005_user_deactivated_and_reactivated(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        w.ops({"op": "set_user_status", "user": "carol", "status": "inactive"})
        await w.sync()
        await w.assert_matches_source("after Carol was deactivated", allow=is_external_denial)
        w.ops({"op": "set_user_status", "user": "carol", "status": "active"})
        await w.sync()
        await w.assert_matches_source("after Carol was reactivated", allow=is_external_denial)

    async def test_tc_boxsim_acl_006_user_deleted(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        w.ops({"op": "delete_user", "user": "hal"})
        await w.sync()
        await w.assert_matches_source("after Hal was deleted from Box", allow=is_external_denial)

    async def test_tc_boxsim_acl_007_inactive_owner(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        w.ops({"op": "set_user_status", "user": "alice", "status": "inactive"})
        await w.sync()
        await w.assert_matches_source("after Alice (an owner) was deactivated", allow=is_external_denial)
        assert w.last_report["boxit-bob"]["oracle"] == 4, w.last_report["boxit-bob"]
        w.ops({"op": "set_user_status", "user": "alice", "status": "active"})
        await w.sync()
        await w.assert_matches_source("after Alice was reactivated", allow=is_external_denial)

    @pytest.mark.xfail(strict=True, reason=KEPT_AVAILABLE)
    async def test_tc_boxsim_acl_011_inactive_owner_content_kept_available(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        w.ops({"op": "set_user_status", "user": "alice", "status": "inactive"})
        await w.sync()
        w.ops({"op": "set_user_status", "user": "alice", "status": "inactive", "keep_content_available": True})
        await w.sync()
        await w.assert_matches_source("while Alice's content is kept available", allow=is_external_denial)

    async def test_tc_boxsim_acl_008_pending_access_only_view_only(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        w.ops({"op": "accept", "collab": "c-priv-erin"},
              {"op": "collaborate", "key": "c-sub-ned", "item": "sub", "who": "user:ned", "role": "viewer",
               "access_only": True},
              {"op": "set_user_status", "user": "bob", "status": "cannot_delete_edit_upload"})
        await w.sync()
        await w.assert_matches_source("after Erin accepted Private, Ned got access-only Sub and Bob went view-only",
                                      allow=is_external_denial)

    async def test_tc_boxsim_acl_009_shared_links(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        w.ops({"op": "set_link", "item": "admin", "access": "company"},
              {"op": "set_link", "item": "priv", "access": "open"},
              {"op": "set_link", "item": "co", "access": "collaborators"},
              {"op": "set_link", "item": "pub", "access": None})
        await w.sync()
        await w.assert_matches_source("after links were added, changed and removed", allow=is_external_denial)

    @pytest.mark.xfail(strict=True, reason=EXTERNAL_DENIED)
    async def test_tc_boxsim_acl_010_external_collaborator(self, box_world: BoxWorld) -> None:
        w = box_world
        assert succeeded(await w.start(base_enterprise()))
        await w.assert_matches_source("the external collaborator on Team")
