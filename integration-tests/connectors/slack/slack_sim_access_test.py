# pyright: ignore-file

"""
Slack on the simulator – who can open what
==========================================

Each test changes who may read a conversation in the simulated workspace, syncs, and checks that every person opens
in PipesHub exactly what Slack lets them read, and that every message, thread and file in scope is held once
(sim_world.py). The people: the admin, full members, a single- and a multi-channel guest, a deactivated user, members
of the Slack Connect channel's other workspace (no account here) and anyone else the workspace has.

  TC-SLSIM-ACL-001  First sync: public, private, Connect and archived channels, guests, a deactivated user
  TC-SLSIM-ACL-002  A member who joins a private channel between syncs opens it afterwards
  TC-SLSIM-ACL-003  A member who leaves a private channel between syncs no longer opens it
  TC-SLSIM-ACL-004  A public channel made private: only its members keep it
  TC-SLSIM-ACL-005  A private channel made public: every full member opens it, guests still do not
  TC-SLSIM-ACL-006  A deactivated user opens nothing; reactivated, opens it all again
  TC-SLSIM-ACL-007  A guest added to a public channel opens that channel and no other
  TC-SLSIM-ACL-008  An archived channel stays open to the same people; unarchived, it still is
  TC-SLSIM-ACL-009  A member deactivated in Slack opens no private channel they are still listed in
                    [F-DEACTIVATED-MEMBER, strict xfail until fixed]
  TC-SLSIM-ACL-010  The deactivated multi-channel guest, reactivated, opens their channels and no other public one
  TC-SLSIM-ACL-011  A file shared into a second channel opens for that channel's readers too (a single-channel guest)

The other tests let the F-DEACTIVATED-MEMBER leak through (logged), so they keep checking everything else.
"""

import pytest
from connectors.slack.sim_world import DEACTIVATED_MEMBER, SlackWorld, succeeded

# The generated workspace (connectors-simulator sources/slack/generate.py): channels by fixed position.
GENERAL, RANDOM, SECRET, ENG, SHARED, PARTNER, OLD_NEWS, HR = (f"C{i:07d}" for i in range(1, 9))


def _people(w: SlackWorld) -> dict[str, dict]:
    return w.sim.expected()["users"]


def _member_not_in(w: SlackWorld, channel: str) -> str:
    """A full, active member who is not in the channel."""
    members = set(w.sim.expected()["channels"][channel]["members"])
    return next(uid for uid, u in _people(w).items()
                if u["active"] and not u["guest"] and uid not in members and u["email"].lower() in w.people)


def _member_of(w: SlackWorld, channel: str) -> str:
    members = w.sim.expected()["channels"][channel]["members"]
    return next(uid for uid in members if uid in _people(w) and _people(w)[uid]["active"]
                and not _people(w)[uid]["admin"] and _people(w)[uid]["email"].lower() in w.people)


def _guest(w: SlackWorld, kind: str) -> str:
    return next(uid for uid, u in _people(w).items() if u["guest"] == kind and u["active"])


@pytest.mark.integration
@pytest.mark.slack_sim
@pytest.mark.asyncio(loop_scope="session")
class TestSlackSimAccess:

    async def test_tc_slsim_acl_001_first_sync(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        await w.assert_matches_source("after the first sync")

    async def test_tc_slsim_acl_002_join_private_channel(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        w.ops({"op": "join", "channel": SECRET, "user": _member_not_in(w, SECRET)})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a member joined secret-plans")

    async def test_tc_slsim_acl_003_leave_private_channel(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        w.ops({"op": "leave", "channel": SECRET, "user": _member_of(w, SECRET)})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a member left secret-plans")

    async def test_tc_slsim_acl_004_public_made_private(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        w.ops({"op": "set_private", "channel": ENG, "private": True})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after eng was made private")

    async def test_tc_slsim_acl_005_private_made_public(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        w.ops({"op": "set_private", "channel": SECRET, "private": False})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after secret-plans was made public")

    async def test_tc_slsim_acl_006_deactivated_and_reactivated(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        uid = _member_of(w, SECRET)
        w.ops({"op": "deactivate", "user": uid})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a member was deactivated")
        w.ops({"op": "reactivate", "user": uid})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the member was reactivated")

    async def test_tc_slsim_acl_007_guest_added_to_channel(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        w.ops({"op": "join", "channel": PARTNER, "user": _guest(w, "single")})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the single-channel guest was added to partner-x")

    async def test_tc_slsim_acl_008_archived_and_unarchived(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        w.ops({"op": "archive", "channel": SECRET})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after secret-plans was archived")
        w.ops({"op": "unarchive", "channel": SECRET})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after secret-plans was unarchived")

    async def test_tc_slsim_acl_010_multi_channel_guest_reactivated(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        guest = next(uid for uid, u in _people(w).items() if u["guest"] == "multi" and not u["active"])
        w.ops({"op": "reactivate", "user": guest})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the multi-channel guest was reactivated")

    async def test_tc_slsim_acl_011_file_shared_into_another_channel(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        exp = w.sim.expected()
        guest = _guest(w, "single")
        target = exp["users"][guest]["channels"][0]
        fid = next(f for cid in exp["bot"]["channels"] for f in exp["channels"][cid]["files"]
                   if f not in exp["users"][guest]["files"])
        sharer = next(m for m in exp["channels"][target]["members"]
                      if m in exp["users"] and exp["users"][m]["active"] and not exp["users"][m]["guest"])
        w.ops({"op": "share", "channel": target, "user": sharer, "file": fid, "text": "Have a look"})
        assert succeeded(await w.sync())
        await w.assert_matches_source(f"after a file was shared into {target}, the single-channel guest's channel")

    @pytest.mark.xfail(strict=True, reason=f"{DEACTIVATED_MEMBER}: a member deactivated in Slack keeps the private "
                       "channels they are still listed in (team/connector.py:1160 re-caches them from the PipesHub "
                       "account's isActive; _channel_permissions grants them)")
    async def test_tc_slsim_acl_009_deactivated_member_keeps_nothing(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        w.ops({"op": "deactivate", "user": _member_of(w, SECRET)})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a member of secret-plans was deactivated", known=True)
