# pyright: ignore-file

"""
Zendesk on the simulator – who can open which ticket and article
================================================================

Each test changes who may read something in the simulated Zendesk account, syncs, and checks that each of 21
people opens in PipesHub exactly what the simulator's oracle (Zendesk's own visibility rules) lets them
read (sim_world.py). The people are described in sim_instances.py: an admin, agents restricted to their groups, to a
private group, to their organization or to tickets assigned to them, custom roles that read everything or add public
groups, a light agent, a follower, an agent who requested a ticket, a suspended and a deleted agent, end users of an
organization that shares its tickets and of one that does not, a CC'd end user, a suspended end user and a person
with no Zendesk account.

  TC-ZDSIM-ACL-001  First sync: every person opens exactly the tickets, files and public articles Zendesk shows them
  TC-ZDSIM-ACL-002  A plan without custom roles (403 on custom_roles): agents' own restrictions still apply
  TC-ZDSIM-ACL-003  Access taken away with no ticket changing: a member leaves a group, an agent is suspended, one is
                    deleted, one is narrowed to assigned tickets; an organization stops sharing, a group turns
                    private, a group is deleted, a customer leaves her organization, one is suspended
  TC-ZDSIM-ACL-004  Access given with no ticket changing: an agent joins a group, a new agent is added, an
                    organization starts sharing, a suspended customer and a suspended agent come back
  TC-ZDSIM-ACL-005  Custom roles change: a role loses its ticket access, an agent changes role, a role gains public
                    groups, the light agent role is narrowed to assigned tickets
  TC-ZDSIM-ACL-006  A deleted user's address given to a new end user: the new account reads its own tickets and
                    nothing the earlier account could; an agent who changes name and address reads under the new one
                    and nothing under the old
  TC-ZDSIM-ACL-007  Segmented Help Center articles: each segment's members open them [strict xfail: the connector
                    syncs only unsegmented articles]
"""

import pytest
from connectors.zendesk.sim_instances import RENAMED, desk
from connectors.zendesk.sim_world import _connector_indexing_models_configured  # noqa: F401 - fixture
from connectors.zendesk.sim_world import ZendeskWorld, succeeded

SEGMENTED_NOT_SYNCED = (
    "The connector syncs only Help Center articles with no user segment (connector.py _is_article_in_scope), so "
    "the members of a segment (staff, signed-in users, a group, an organization, named users) cannot open an "
    "article Zendesk shows them."
)


def is_segmented_denial(problem: dict) -> bool:
    return problem["type"] == "DENIED:segmented-article"


@pytest.mark.integration
@pytest.mark.zendesk_sim
@pytest.mark.asyncio(loop_scope="session")
class TestZendeskSimAccess:

    async def test_tc_zdsim_acl_001_first_sync_access_matrix(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        assert succeeded(await w.start(desk()))
        await w.assert_matches_source("after the first sync of an account with every kind of access")

    async def test_tc_zdsim_acl_002_plan_without_custom_roles(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        account = desk()
        # A plan without custom roles: only the system roles exist, and agents carry their own restriction.
        account["custom_roles"] = [r for r in account["custom_roles"] if r["key"] in ("r_admin", "r_light")]
        restriction = {"lead": None, "ada": "groups", "asa": "assigned"}
        for user in account["users"]:
            if user["key"] in restriction:
                user.pop("custom_role")
                user["ticket_restriction"] = restriction[user["key"]]
        assert succeeded(await w.start(account, behaviours={"custom_roles_plan": "forbidden"}))
        await w.assert_matches_source("on a plan whose custom roles answer 403")

    async def test_tc_zdsim_acl_003_access_taken_away(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        assert succeeded(await w.start(desk()))
        w.ops({"op": "remove_membership", "user": "sam", "group": "support"},
              {"op": "update_user", "user": "bill", "suspended": True},
              {"op": "update_user", "user": "sue", "active": False},
              {"op": "update_user", "user": "gil", "ticket_restriction": "assigned"},
              {"op": "update_user", "user": "cc", "suspended": True})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a member left a group, agents were suspended, deleted or narrowed")
        w.ops({"op": "update_org", "org": "org_shared", "shared_tickets": False},
              {"op": "update_group", "group": "billing", "is_public": False},
              {"op": "update_group", "group": "secret", "deleted": True},
              {"op": "update_user", "user": "pia", "organization": None},
              {"op": "update_user", "user": "nora", "suspended": True})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after an organization stopped sharing, a group turned private, one was "
                                      "deleted, a customer left her organization and one was suspended")

    async def test_tc_zdsim_acl_004_access_given(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        assert succeeded(await w.start(desk()))
        w.ops({"op": "add_membership", "user": "sam", "group": "billing"},
              {"op": "add_user", "key": "newbie", "name": "New Agent", "email": "newbie@simcorp.example.com",
               "role": "agent", "groups": ["secret"], "ticket_restriction": "groups"},
              {"op": "update_org", "org": "org_private", "shared_tickets": True},
              {"op": "update_user", "user": "sid", "suspended": False},
              {"op": "update_user", "user": "ned", "suspended": False})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after an agent joined Billing, a new agent joined Secret, Private Org started "
                                      "sharing and two suspended people came back")

    async def test_tc_zdsim_acl_005_custom_roles_change(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        assert succeeded(await w.start(desk()))
        w.ops({"op": "update_custom_role", "role": "r_lead", "ticket_access": "assigned-only"},
              {"op": "update_user", "user": "asa", "custom_role": "r_advisor"},
              {"op": "update_custom_role", "role": "r_advisor", "ticket_access": "within-groups"},
              {"op": "update_custom_role", "role": "r_light", "ticket_access": "assigned-only"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after roles lost or changed their ticket access and an agent changed role")
        w.ops({"op": "update_custom_role", "role": "r_advisor", "ticket_access": "within-groups-and-public-groups"},
              {"op": "update_custom_role", "role": "r_lead", "ticket_access": "all"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after roles gained public groups and all tickets again")

    async def test_tc_zdsim_acl_006_reused_address(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        assert succeeded(await w.start(desk()))
        # Zendesk keeps a deleted user's tickets; PipesHub keys people by e-mail, so the new holder of the address is
        # the same PipesHub person and must lose what the earlier account could read.
        w.ops({"op": "update_user", "user": "nora", "active": False},
              {"op": "add_user", "key": "nora2", "name": "Nora Again", "email": "nora@simcorp.example.com"},
              {"op": "add_ticket", "key": "t_nora2", "subject": "From the new holder", "requester": "nora2",
               "group": "support"},
              {"op": "update_user", "user": "sam", "active": False},
              {"op": "add_user", "key": "sam2", "name": "Sam Customer", "email": "sam@simcorp.example.com"},
              {"op": "update_user", "user": "lia", "name": "Lia Renamed", "email": RENAMED})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after an end user's and an agent's addresses went to new end users and the "
                                      "light agent changed her name and address")

    @pytest.mark.xfail(strict=True, reason=SEGMENTED_NOT_SYNCED)
    async def test_tc_zdsim_acl_007_segmented_articles(self, zendesk_world: ZendeskWorld) -> None:
        w = zendesk_world
        assert succeeded(await w.start(desk()))
        denied = await w.assert_matches_source("after the first sync", allow=is_segmented_denial)
        segmented = sorted({p["record"] for p in await w.differences() if is_segmented_denial(p)})
        assert not segmented, f"members of a segment cannot open its articles: {segmented} ({len(denied)} denials)"
