# pyright: ignore-file

"""
Slack on the simulator – throttling and failures lose nothing
=============================================================

  TC-SLSIM-FAIL-001  429s with Retry-After on conversations.history: the first sync still gets everything
  TC-SLSIM-FAIL-002  A transient 503 on conversations.replies: nobody loses anything, and the next sync is complete
  TC-SLSIM-FAIL-003  One channel's history refused (not_in_channel) in a full sync: its records stay
  TC-SLSIM-FAIL-004  users.list failing in a full sync: nobody loses access to anything
  TC-SLSIM-FAIL-005  A revoked token: the sync is not a success and nothing is removed
  TC-SLSIM-FAIL-006  An archived private channel whose member list turns unreadable keeps its members' access
  TC-SLSIM-FAIL-007  A history read failing part way through a sync with new messages: nothing lost, the next sync
                     complete
"""

import pytest
from connectors.slack.sim_world import SlackWorld, fault, succeeded

SECRET = "C0000003"


@pytest.mark.integration
@pytest.mark.slack_sim
@pytest.mark.asyncio(loop_scope="session")
class TestSlackSimFailure:

    async def test_tc_slsim_fail_001_rate_limited_history(self, slack_world: SlackWorld) -> None:
        w = slack_world
        w.sim.reset()
        w.faults(fault("conversations.history", {"type": "rate_limit", "capacity": 3, "refill_per_s": 0.5}))
        assert succeeded(await w.start(reset=False)), "a sync throttled with Retry-After did not succeed"
        w.clear_faults()
        await w.assert_matches_source("after a first sync throttled on conversations.history")

    async def test_tc_slsim_fail_002_transient_replies_failure(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        before = await w.holdings()
        w.faults(fault("conversations.replies", {"type": "status", "code": 503}, max_times=2))
        await w.sync(full=True)
        w.clear_faults()
        await w.assert_nothing_lost(before, "after a full sync with two 503s on conversations.replies")
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a clean sync")

    async def test_tc_slsim_fail_003_history_refused_for_one_channel(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        before = await w.holdings()
        refused = {"type": "shape", "ops": [{"path": "ok", "value": False}, {"path": "error", "value": "not_in_channel"},
                                            {"path": "messages", "delete": True}]}
        w.faults(fault("conversations.history", refused, query=rf"(^|&)channel={SECRET}(&|$)"))
        await w.sync(full=True)
        w.clear_faults()
        await w.assert_nothing_lost(before, "after a full sync that could not read secret-plans")
        await w.assert_matches_source("after a full sync that could not read secret-plans")

    async def test_tc_slsim_fail_004_user_list_failure(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        before = await w.holdings()
        w.faults(fault("users.list", {"type": "status", "code": 503}))
        await w.sync(full=True)
        w.clear_faults()
        await w.assert_nothing_lost(before, "after a full sync that could not list users")
        await w.assert_matches_source("after a full sync that could not list users")

    async def test_tc_slsim_fail_005_revoked_token(self, slack_world: SlackWorld) -> None:
        w = slack_world
        w.sim.reset()
        token = w.mint_bot_token()
        assert succeeded(await w.start(reset=False, token=token))
        before = await w.holdings()
        w.sim.call("POST", "/_sim/slack/tokens/revoke", {"token": token})
        assert not succeeded(await w.sync()), "a sync with a revoked token reported success"
        await w.assert_nothing_lost(before, "after a sync with a revoked token")

    async def test_tc_slsim_fail_006_archived_private_members_unreadable(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        w.ops({"op": "archive", "channel": SECRET})
        assert succeeded(await w.sync())
        before = await w.holdings()
        refused = {"type": "shape", "ops": [{"path": "ok", "value": False}, {"path": "error", "value": "not_in_channel"},
                                            {"path": "members", "delete": True}]}
        w.faults(fault("conversations.members", refused, query=rf"(^|&)channel={SECRET}(&|$)"))
        await w.sync(full=True)
        w.clear_faults()
        await w.assert_nothing_lost(before, "after a full sync that could not read archived secret-plans' members")
        await w.assert_matches_source("after a full sync that could not read archived secret-plans' members")

    async def test_tc_slsim_fail_007_history_fails_part_way(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        people = w.sim.expected()["users"]
        poster = next(uid for uid in w.sim.expected()["channels"][SECRET]["members"]
                      if uid in people and people[uid]["active"])
        w.ops(*[{"op": "post", "channel": SECRET, "user": poster, "text": f"During an outage {i}"} for i in range(3)])
        before = await w.holdings()
        w.faults(fault("conversations.history", {"type": "status", "code": 503}, after_n=1, max_times=1))
        await w.sync()
        w.clear_faults()
        await w.assert_nothing_lost(before, "after a sync whose second history read failed")
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the clean sync that followed")
