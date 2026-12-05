# pyright: ignore-file

"""
Outlook on the Microsoft Graph simulator: who sees what after a first sync
=========================================================================

  TC-OLSIM-ACC-001  Every probed person sees exactly their own mail (every folder but Deleted Items and hidden ones,
                    attachments with their mail) and the conversations of the Microsoft 365 groups they belong to;
                    nothing missing, stale or stored twice
  TC-OLSIM-ACC-002  Delegates, people a folder is shared with and members of a shared mailbox do not see that mail in
                    PipesHub; a disabled person, a guest and an account the organisation does not know see no mail
"""

import pytest

from connectors.onedrive.graph_sim_world import GraphWorld, succeeded


@pytest.mark.integration
@pytest.mark.outlook_sim
@pytest.mark.asyncio(loop_scope="session")
class TestOutlookSimAccess:

    async def test_tc_olsim_acc_001_first_sync_matches_microsoft(self, outlook_sim_world: GraphWorld) -> None:
        w = outlook_sim_world
        assert succeeded(await w.start())
        await w.assert_matches_source("after the first sync")

    async def test_tc_olsim_acc_002_only_their_own_mail(self, outlook_sim_world: GraphWorld) -> None:
        w = outlook_sim_world
        assert succeeded(await w.start())
        o = w.oracle()
        records = await w.records()
        mail = {r["id"]: r["externalRecordId"] for r in records if r["recordType"] == "MAIL"}
        users = {u["email"].lower(): u for u in w.users()}
        delegated = 0
        for email, user in w.people.items():
            readable = set(w.sim.access(email, "outlook").get("outlook_ids") or [])
            others = readable - o.may[email]   # mail Microsoft opens to them that is not theirs
            delegated += bool(others)
            seen = {mail[i] for i in w.kh_listing(user) if i in mail}
            assert not seen & others, f"{email} sees mail of a mailbox they are only a delegate of: {sorted(seen & others)[:5]}"
            u = users.get(email)
            if u is None or not u["active"] or u["user_type"] == "Guest":
                assert not seen, f"{email} (no mailbox synced for them) sees mail"
        assert delegated, "no probed person holds delegate or shared-folder access, so nothing was checked"
