# pyright: ignore-file

"""
OneDrive on the Microsoft Graph simulator: who sees what after a first sync
==========================================================================

  TC-ODSIM-ACC-001  Every probed person (the org admin, members, people reached only through groups, sharing links and
                    "everyone except external users", guests, disabled people, an account the organisation does not
                    know, pinned people) sees exactly the OneDrive items Microsoft lets them open, within the
                    connector's reach; nothing missing, stale or stored twice
  TC-ODSIM-ACC-002  A disabled person and a PipesHub account outside the organisation see nothing; a guest sees only
                    what was shared with them
  TC-ODSIM-ACC-003  An item shared with "Everyone except external users" reaches every member [known bug: strict xfail]
  TC-ODSIM-ACC-004  A specific-people link that expired opens nothing in PipesHub either [known bug: strict xfail]

Every comparison tolerates DENIED through an organization or anyone link the person redeemed: Graph never lists
redeemers, so the connector grants nobody through such a link on purpose (graph_sim_world.REDEEMED_LINK).
"""

import pytest

from connectors.onedrive.graph_sim_world import GraphWorld, onedrive_known, succeeded


@pytest.mark.integration
@pytest.mark.onedrive_sim
@pytest.mark.asyncio(loop_scope="session")
class TestOneDriveSimAccess:

    async def test_tc_odsim_acc_001_first_sync_matches_microsoft(self, onedrive_sim_world: GraphWorld) -> None:
        w = onedrive_sim_world
        assert succeeded(await w.start())
        await w.assert_matches_source("after the first sync", allow=onedrive_known(w))

    async def test_tc_odsim_acc_002_disabled_guest_and_outsider(self, onedrive_sim_world: GraphWorld) -> None:
        w = onedrive_sim_world
        assert succeeded(await w.start())
        users = {u["email"].lower(): u for u in w.users()}
        disabled = {e for e, u in users.items() if not u["active"]} & set(w.people)
        guests = {e for e, u in users.items() if u["user_type"] == "Guest" and u["active"]} & set(w.people)
        outsiders = set(w.people) - set(users)
        assert disabled and outsiders, f"no disabled person or outsider was probed: {sorted(w.people)}"
        o = w.oracle()
        for email in disabled | outsiders:
            assert not o.may[email], f"the simulator lets {email} read OneDrive items"
            assert not w.kh_listing(w.people[email]), f"{email} sees OneDrive records"
        held = {r["id"]: r["externalRecordId"] for r in await w.records()}
        for email in guests:
            seen = {held[i] for i in w.kh_listing(w.people[email]) if i in held}
            assert seen <= o.may[email], f"guest {email} sees more than was shared with them: {sorted(seen - o.may[email])}"

    @pytest.mark.xfail(strict=True, reason=(
        "OneDriveConnector._convert_to_permissions reads grantedToV2.user and .group only; the 'Everyone except "
        "external users' claim (grantedToV2.siteUser, loginName c:0-.f|rolemanager|spo-grid-all-users/<tenant>) is "
        "dropped, so no member gets the items it shares"))
    async def test_tc_odsim_acc_003_everyone_except_external_users(self, onedrive_sim_world: GraphWorld) -> None:
        w = onedrive_sim_world
        assert succeeded(await w.start())
        o = w.oracle()
        users = {u["email"].lower(): u for u in w.users()}
        held = {r["externalRecordId"]: r["id"] for r in await w.records()}
        for email in sorted(e for e in w.people if users.get(e, {}).get("user_type") == "Member"):
            candidates = sorted(o.must[email] & set(held))[:200]
            why = w.sim.explain(email, "onedrive", candidates)
            target = next((i for i in candidates if (v := why.get(i, {}).get("via") or [])
                           and all(x.startswith("everyone=") for x in v)), None)
            if target:
                assert held[target] in w.kh_listing(w.people[email]), (
                    f"{email} may open {target} through 'Everyone except external users', and PipesHub hides it")
                return
        pytest.skip("no probed member reaches an item only through 'Everyone except external users'")

    @pytest.mark.xfail(strict=True, reason=(
        "OneDriveConnector._convert_to_permissions grants a link's grantedToIdentitiesV2 without checking its "
        "expirationDateTime, so the people of an expired specific-people link keep the item"))
    async def test_tc_odsim_acc_004_expired_link_opens_nothing(self, onedrive_sim_world: GraphWorld) -> None:
        w = onedrive_sim_world
        expired = w.sim.advance(od_link_expire=3).get("od_link_expire", [])
        assert expired, "the simulator expired no link"
        assert succeeded(await w.start())
        held = {r["id"]: r["externalRecordId"] for r in await w.records()}
        o = w.oracle()
        leaks = [(e, x) for e in sorted(w.people) for x in {held[i] for i in w.kh_listing(w.people[e]) if i in held}
                 if x not in o.may[e]
                 and w.sim.explain(e, "onedrive", [x]).get(x, {}).get("reason") == "expired-link"]
        assert not leaks, f"people of an expired link still see the item: {leaks[:5]}"
