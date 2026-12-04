# pyright: ignore-file

"""
Slack on the simulator – what reaches PipesHub, and when
========================================================

  TC-SLSIM-SYNC-001  New messages, a new thread and a reply to a thread of the last day arrive on the next sync; a
                     reply to an older thread on the next full sync (the connector looks back one day for replies)
  TC-SLSIM-SYNC-002  The simulator's next seeded batch (posts and a join or leave) arrives on the next sync
  TC-SLSIM-SYNC-003  A full sync keeps every record id, and picks up a message the incremental sync could not see
  TC-SLSIM-SYNC-004  More messages than one history page (1,000) in one channel all arrive
  TC-SLSIM-SYNC-005  Edits to a message of the last day and an older one reach their records on a full sync
  TC-SLSIM-SYNC-006  An edit to a message of the last day reaches its record on the next incremental sync (the
                     day an incremental sync reads again, _reconcile_channel_window)
  TC-SLSIM-DEL-001   Of the last day: a deleted message, reply, burst member and thread parent with replies (a
                     tombstone) leave PipesHub on the next sync; the thread's replies stay
  TC-SLSIM-DEL-002   Older than a day: a deleted parent with replies, reply and message leave on the next full sync
                     (an incremental sync looks back one day for deletions)
"""

import asyncio
import time

import pytest
from connectors.slack.sim_world import SETTLE_TIMEOUT_SEC, SlackWorld, fmt, succeeded

GENERAL, RANDOM, SECRET, ENG = "C0000001", "C0000002", "C0000003", "C0000004"


def _history(w: SlackWorld, channel: str) -> list[dict]:
    return w.sim._pages("conversations.history", "messages", channel=channel)


def _poster(w: SlackWorld, channel: str) -> str:
    """An active full member of the channel, to post as."""
    people = w.sim.expected()["users"]
    return next(uid for uid in w.sim.expected()["channels"][channel]["members"]
                if uid in people and people[uid]["active"] and not people[uid]["guest"])


def _edit_targets(w: SlackWorld) -> tuple[dict, dict]:
    """Two plain messages of random: the newest (of the last day) and one more than a day old."""
    msgs = [m for m in _history(w, RANDOM) if m.get("subtype") is None and not m.get("reply_count")]
    day_ago = time.time() - 86400
    return (next(m for m in msgs if float(m["ts"]) > day_ago + 3600),
            next(m for m in msgs if float(m["ts"]) < day_ago - 3600))


async def _revised(w: SlackWorld, channel: str, ts: str, revision: str) -> bool:
    """Whether the record holding the message gets another revision (graph writes land a little after a sync)."""
    deadline = time.monotonic() + SETTLE_TIMEOUT_SEC
    while (await w.holder(channel, ts))["externalRevisionId"] == revision:
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(10)
    return True


@pytest.mark.integration
@pytest.mark.slack_sim
@pytest.mark.asyncio(loop_scope="session")
class TestSlackSimSync:

    async def test_tc_slsim_sync_001_new_messages_and_replies(self, slack_world: SlackWorld) -> None:
        w = slack_world
        w.sim.reset()
        who, now = _poster(w, GENERAL), time.time()
        recent, older = w.ops({"op": "post", "channel": GENERAL, "user": who, "text": "This morning", "at": now - 12 * 3600},
                              {"op": "post", "channel": GENERAL, "user": who, "text": "Yesterday", "at": now - 30 * 3600})
        w.ops(*[{"op": "post", "channel": GENERAL, "user": who, "thread_ts": fmt(p["ts"]), "text": "First reply",
                 "at": p["ts"] / 1e6 + 60} for p in (recent, older)])
        assert succeeded(await w.start(reset=False))
        new = w.ops({"op": "post", "channel": GENERAL, "user": who, "text": "A new message after the first sync"},
                    {"op": "post", "channel": SECRET, "user": _poster(w, SECRET), "text": "Private news"})
        late = w.ops({"op": "post", "channel": GENERAL, "user": who, "thread_ts": fmt(new[0]["ts"]), "text": "New thread"},
                     {"op": "post", "channel": GENERAL, "user": who, "thread_ts": fmt(recent["ts"]), "text": "Late"},
                     {"op": "post", "channel": GENERAL, "user": who, "thread_ts": fmt(older["ts"]), "text": "Later"})
        assert succeeded(await w.sync())
        # A reply to a thread started more than a day before the sync is found by the next full sync only
        # (team/connector.py _sync_thread_growth, THREAD_GROWTH_LOOKBACK_SECONDS): documented, so allowed here.
        problems, _ = await w.differences()
        unexpected = [p for p in problems if "known" not in p
                      and not (p["type"] == "MISSING" and p.get("ts") == fmt(late[2]["ts"]))]
        assert not unexpected, f"after new messages and late replies: {unexpected[:25]}"
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source("after new messages and late replies, and a full sync")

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

    async def test_tc_slsim_sync_005_edits_on_full_sync(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        recent, old = _edit_targets(w)
        before = {m["ts"]: (await w.holder(RANDOM, m["ts"]))["externalRevisionId"] for m in (recent, old)}
        w.edit(RANDOM, recent["ts"], "Edited today")
        w.edit(RANDOM, old["ts"], "Edited, two days on")
        assert succeeded(await w.sync(full=True))
        for m in (recent, old):
            assert await _revised(w, RANDOM, m["ts"], before[m["ts"]]), (
                f"an edit to message {m['ts']} did not reach its record on a full sync")
        await w.assert_matches_source("after two edits and a full sync")

    async def test_tc_slsim_sync_006_edit_on_incremental_sync(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        recent, _ = _edit_targets(w)
        before = (await w.holder(RANDOM, recent["ts"]))["externalRevisionId"]
        w.edit(RANDOM, recent["ts"], "Edited today")
        assert succeeded(await w.sync())
        assert await _revised(w, RANDOM, recent["ts"], before), (
            "an edit to a message of the last day did not reach its record on the next sync")

    async def test_tc_slsim_del_001_deletions(self, slack_world: SlackWorld) -> None:
        w = slack_world
        w.sim.reset()
        who, at = _poster(w, GENERAL), time.time() - 6 * 3600
        # Inside the last day, which an incremental sync reads again to find deletions (_reconcile_channel_window).
        planted = w.ops(*[{"op": "post", "channel": GENERAL, "user": who, "text": t, "at": at + k * 600}
                          for k, t in enumerate(("Parent A", "Parent B", "Alone"))],
                        *[{"op": "post", "channel": GENERAL, "user": who, "text": f"Burst {k}", "at": at + 3000 + k * 20}
                          for k in range(3)])
        parent_a, parent_b, alone, burst = planted[0], planted[1], planted[2], planted[3:]
        replies = w.ops(*[{"op": "post", "channel": GENERAL, "user": who, "thread_ts": fmt(p["ts"]), "text": f"Reply {k}",
                           "at": p["ts"] / 1e6 + 60 + k * 60} for p in (parent_a, parent_b) for k in range(2)])
        assert succeeded(await w.start(reset=False))
        w.ops({"op": "delete", "channel": GENERAL, "ts": fmt(parent_a["ts"])},  # keeps its replies: a tombstone
              {"op": "delete", "channel": GENERAL, "ts": fmt(replies[2]["ts"])},  # parent B's first reply
              {"op": "delete", "channel": GENERAL, "ts": fmt(alone["ts"])},
              {"op": "delete", "channel": GENERAL, "ts": fmt(burst[1]["ts"])})
        assert succeeded(await w.sync())
        await w.assert_matches_source("after a parent with replies, a reply, a message and a burst's middle were deleted")

    async def test_tc_slsim_del_002_old_deletions_then_full_sync(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        day_ago = time.time() - 86400
        msgs = [m for m in _history(w, GENERAL) if m.get("subtype") is None and float(m["ts"]) < day_ago]
        parent = next(m for m in msgs if m.get("reply_count"))
        other = next(m for m in msgs if m.get("reply_count") and m["ts"] != parent["ts"])
        last_reply = w.sim._pages("conversations.replies", "messages", channel=GENERAL, ts=other["ts"])[-1]
        single = next(m for m in msgs if not m.get("reply_count") and not m.get("files"))
        w.ops({"op": "delete", "channel": GENERAL, "ts": parent["ts"]},
              {"op": "delete", "channel": GENERAL, "ts": last_reply["ts"]},
              {"op": "delete", "channel": GENERAL, "ts": single["ts"]})
        # Older than the day an incremental sync reads again: a full sync finds these deletions.
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source("after older deletions and a full sync")
