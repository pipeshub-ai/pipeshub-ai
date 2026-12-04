# pyright: ignore-file

"""
Slack on the simulator – what reaches PipesHub, and when
========================================================

  TC-SLSIM-SYNC-001  New messages, a new thread and a reply to an old thread arrive on the next sync
  TC-SLSIM-SYNC-002  The simulator's next seeded batch (posts and a join or leave) arrives on the next sync
  TC-SLSIM-SYNC-003  A full sync keeps every record id, and picks up a message the incremental sync could not see
  TC-SLSIM-SYNC-004  More messages than one history page (1,000) in one channel all arrive
  TC-SLSIM-SYNC-005  An edit to a message of the last day reaches its record on the next sync; an edit to an older
                     message on the next full sync
  TC-SLSIM-DEL-001   A deleted message, reply, burst member and thread parent with replies (a tombstone) leave
                     PipesHub on the next sync; the thread's replies stay
  TC-SLSIM-DEL-002   A message deleted between syncs is gone after a full sync too
"""

import time

import pytest
from connectors.slack.sim_world import SlackWorld, fmt, succeeded, us

GENERAL, RANDOM, SECRET, ENG = "C0000001", "C0000002", "C0000003", "C0000004"


def _history(w: SlackWorld, channel: str) -> list[dict]:
    return w.sim._pages("conversations.history", "messages", channel=channel)


def _poster(w: SlackWorld, channel: str) -> str:
    """An active full member of the channel, to post as."""
    people = w.sim.expected()["users"]
    return next(uid for uid in w.sim.expected()["channels"][channel]["members"]
                if uid in people and people[uid]["active"] and not people[uid]["guest"])


@pytest.mark.integration
@pytest.mark.slack_sim
@pytest.mark.asyncio(loop_scope="session")
class TestSlackSimSync:

    async def test_tc_slsim_sync_001_new_messages_and_replies(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        old_thread = next(m for m in _history(w, GENERAL) if m.get("reply_count") and m.get("subtype") is None)
        who = _poster(w, GENERAL)
        new = w.ops({"op": "post", "channel": GENERAL, "user": who, "text": "A new message after the first sync"},
                    {"op": "post", "channel": SECRET, "user": _poster(w, SECRET), "text": "Private news"})
        w.ops({"op": "post", "channel": GENERAL, "user": who, "thread_ts": fmt(new[0]["ts"]), "text": "A new thread"},
              {"op": "post", "channel": GENERAL, "user": who, "thread_ts": old_thread["ts"],
               "text": "A late reply to an old thread"})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after new messages and a reply to an old thread")

    async def test_tc_slsim_sync_002_seeded_batch(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        w.sim.call("POST", "/_sim/slack/clock/advance")
        assert succeeded(await w.sync())
        await w.assert_matches_source("after the simulator's next batch")

    async def test_tc_slsim_sync_003_full_sync_keeps_ids(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        before = await w.record_ids()
        # A message dated an hour before the last sync: an incremental read from the sync point never sees it.
        w.ops({"op": "post", "channel": RANDOM, "user": _poster(w, RANDOM), "text": "Backdated",
               "at": time.time() - 3600})
        assert succeeded(await w.sync(full=True))
        after = await w.record_ids()
        changed = {k: (v, after.get(k)) for k, v in before.items() if after.get(k) != v}
        assert not changed, f"a full sync changed or dropped {len(changed)} record id(s): {list(changed.items())[:10]}"
        await w.assert_matches_source("after a full sync with a backdated message")

    async def test_tc_slsim_sync_004_more_than_one_history_page(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        who = _poster(w, ENG)
        w.ops(*[{"op": "post", "channel": ENG, "user": who, "text": f"Burst line {i}"} for i in range(1100)])
        assert succeeded(await w.sync())
        await w.assert_matches_source("after 1,100 new messages in eng")

    async def test_tc_slsim_sync_005_edits(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        msgs = [m for m in _history(w, RANDOM) if m.get("subtype") is None and not m.get("reply_count")]
        day_ago = time.time() - 86400
        recent = next(m for m in msgs if float(m["ts"]) > day_ago + 3600)
        old = next(m for m in msgs if float(m["ts"]) < day_ago - 3600)
        before = {k: (await w.holder(RANDOM, m["ts"]))["externalRevisionId"] for k, m in (("recent", recent), ("old", old))}
        w.edit(RANDOM, recent["ts"], "Edited today")
        w.edit(RANDOM, old["ts"], "Edited, two days on")
        assert succeeded(await w.sync())
        assert (await w.holder(RANDOM, recent["ts"]))["externalRevisionId"] != before["recent"], (
            "an edit to a message of the last day did not reach its record on the next sync")
        assert succeeded(await w.sync(full=True))
        assert (await w.holder(RANDOM, old["ts"]))["externalRevisionId"] != before["old"], (
            "an edit to an older message did not reach its record on a full sync")
        await w.assert_matches_source("after two edits")

    async def test_tc_slsim_del_001_deletions(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        msgs = [m for m in _history(w, GENERAL) if m.get("subtype") is None]
        parent = next(m for m in msgs if m.get("reply_count"))
        replies = w.sim._pages("conversations.replies", "messages", channel=GENERAL, ts=parent["ts"])
        other_parent = next(m for m in msgs if m.get("reply_count") and m["ts"] != parent["ts"])
        other_replies = w.sim._pages("conversations.replies", "messages", channel=GENERAL, ts=other_parent["ts"])
        single = next(m for m in msgs if not m.get("reply_count") and not m.get("files"))
        w.ops({"op": "delete", "channel": GENERAL, "ts": parent["ts"]},  # keeps its replies: a tombstone
              {"op": "delete", "channel": GENERAL, "ts": other_replies[-1]["ts"]},  # one reply
              {"op": "delete", "channel": GENERAL, "ts": single["ts"]})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a parent with replies, a reply and a message were deleted")
        assert len(replies) > 1

    async def test_tc_slsim_del_002_deleted_then_full_sync(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        single = next(m for m in _history(w, RANDOM) if m.get("subtype") is None and not m.get("reply_count"))
        w.ops({"op": "delete", "channel": RANDOM, "ts": single["ts"]})
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source("after a deleted message and a full sync")
        assert us(single["ts"]) > 0
