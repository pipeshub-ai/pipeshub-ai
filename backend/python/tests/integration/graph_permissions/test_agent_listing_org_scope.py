"""The agent listing, the agent read and the agent access check, across organisations (both graph engines).

``get_agent`` with an organisation returns only an agent of it. ``get_all_agents`` must list only agents of the request's organisation to a user of it, as ``check_agent_permission`` now decides:
a forged direct grant from an org-B user onto an org-A agent, or org A's organisation grant forged onto an org-B agent, lists nothing.
Also guards the "creator gone" consequence of the creator proxy: a soft-deleted creator (``isActive`` false, the product's user
deletion) keeps the agent reachable for its organisation, and a whitespace organisation gives nothing.
"""

from __future__ import annotations

import pytest

from . import test_agent_permission_org_scope as _world
from .test_agent_permission_org_scope import (
    AG_A,
    AG_B,
    AG_B_ORG,
    OA,
    OB,
    UA,
    UA2,
    UB,
)

be = _world.be          # the fixture of the world, collected here under its own name

pytestmark = pytest.mark.integration


def _ids(result: object) -> set[str]:
    agents = result.get("agents", []) if isinstance(result, dict) else (result or [])
    return {a.get("_key") or a.get("id") for a in agents if isinstance(a, dict)}


async def test_the_listing_holds_the_users_own_agent(be) -> None:
    assert AG_A in _ids(await be.provider.get_all_agents(UA, OA))


@pytest.mark.parametrize(("user", "org", "foreign"), [
    (UB, OB, AG_A),         # a forged direct grant from an org-B user onto an org-A agent, listed in org B
    (UB, OA, AG_A),         # the same user named in an org-A request
    (UA2, OA, AG_B_ORG),    # org A's organisation grant forged onto an org-B agent
    (UA, OA, AG_B),         # a forged direct grant from an org-A user onto an org-B agent
])
async def test_the_listing_holds_no_agent_of_another_org(be, user: str, org: str, foreign: str) -> None:
    assert foreign not in _ids(await be.provider.get_all_agents(user, org))


async def _set_active(be, user: str, active: bool) -> None:
    if hasattr(be, "_aql"):
        await be._aql("UPDATE {_key: @k, isActive: @a} IN users", {"k": user, "a": active})
    else:
        await be.provider.client.execute_query("MATCH (u:User {id: $k}) SET u.isActive = $a", parameters={"k": user, "a": active})


async def test_a_soft_deleted_creator_keeps_the_agent_of_the_org(be) -> None:
    await _set_active(be, UA, False)
    got = await be.provider.check_agent_permission(AG_A, UA2, OA)
    assert got is not None and got["access_type"] == "ORG"


@pytest.mark.parametrize("org", [" ", "  "])
async def test_a_whitespace_org_gives_nothing(be, org: str) -> None:
    assert await be.provider.check_agent_permission(AG_A, UA, org) is None


@pytest.mark.parametrize(("agent", "org", "found"), [
    (AG_A, OA, True),       # the agent of the organisation asked for
    (AG_A, OB, False),      # an org-A agent read in an org-B request
    (AG_B, OA, False),      # an org-B agent read in an org-A request
    (AG_A, "", False),      # no organisation named
    (AG_A, " ", False),
])
async def test_get_agent_with_an_org_returns_only_an_agent_of_it(be, agent: str, org: str, found: bool) -> None:
    got = await be.provider.get_agent(agent, org)
    assert (got is not None) is found


async def test_get_agent_without_an_org_is_unscoped_for_the_callers_that_check_it_themselves(be) -> None:
    assert await be.provider.get_agent(AG_A) is not None
