# pyright: ignore-file

"""
Slack on the simulator – the fields a chat record answers by
===========================================================

  TC-SLSIM-FIELD-001  Who posted: a person's burst is HUMAN with no app, an app's is APP with its app id and name, a
                      person and an app together are MIXED, an incoming webhook is APP keyed by its bot id with no
                      name (the per-post ``username`` is never read as the app's name)
  TC-SLSIM-FIELD-002  In a thread: the channel record of a thread's root is not in a thread, the thread's record is;
                      a reply also sent to the channel is in a thread wherever it is held (its thread, and the
                      channel when the connector keeps a copy there)
  TC-SLSIM-FIELD-003  Links: a rich_text link, a mrkdwn link in a section block and a legacy attachment's title_link
                      each make a record link a web address; plain text does not
  TC-SLSIM-FIELD-004  Channel kind: a public channel's group is PUBLIC, a private one's PRIVATE (a channel Slack names
                      neither way is unknown; Slack always says, so only the unit tests reach that case)
  TC-SLSIM-FIELD-005  With app messages not indexed the connector is marked; a full sync with them indexed clears it

The posts go into quiet stretches of the channel's history (no other message within the burst window either side), so
each one is a record of its own whatever the seeded workspace holds.
"""

import os
import time
from typing import Any

import pytest
from connectors.slack.sim_world import Scope, SlackWorld, fmt, indexing, succeeded, us

GENERAL, SECRET = "C0000001", "C0000003"
BURST_GAP_S = 300  # common/bursts.py BURST_WINDOW_SECONDS
APP_A = {"id": "A0SIMAPP01", "bot_id": "B0SIMAPP01", "name": "Build Watcher"}
APP_B = {"id": "A0SIMAPP02", "bot_id": "B0SIMAPP02", "name": "Deploy Bell"}
HOOK = {"bot_id": "B0SIMHOOK1", "username": "Dana Example"}
ARANGO = os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango"


def _poster(w: SlackWorld, channel: str) -> str:
    people = w.sim.expected()["users"]
    return next(uid for uid in w.sim.expected()["channels"][channel]["members"]
                if uid in people and people[uid]["active"] and not people[uid]["guest"])


def _quiet_slots(w: SlackWorld, channel: str, n: int, span_s: int) -> list[float]:
    """``n`` start times, newest first, each with ``span_s`` seconds free and no message within two burst windows."""
    taken = sorted(float(m["ts"]) for m in w.sim._pages("conversations.history", "messages", channel=channel))
    margin, out, t = 2 * BURST_GAP_S, [], time.time() - 2 * 86400
    while len(out) < n:
        if not any(t - margin <= x <= t + span_s + margin for x in taken):
            out.append(t)
            t -= span_s + 2 * margin
        else:
            t -= 600
        assert t > time.time() - 25 * 86400, "no quiet stretch left in the sync window"
    return out


def _post(w: SlackWorld, channel: str, at: float, **op: Any) -> str:
    op.setdefault("user", _poster(w, channel))
    return fmt(w.ops({"op": "post", "channel": channel, "at": at, **op})[0]["ts"])


async def _messages(w: SlackWorld) -> list[dict[str, Any]]:
    """Every live chat record of the connector with its message node's fields."""
    params = {"c": w.connector_id}
    if ARANGO:
        rows = await w.graph.execute_query(
            "FOR r IN records FILTER r.connectorId == @c AND r.recordType == 'MESSAGE' AND r.isDeleted != true "
            "LET m = DOCUMENT(CONCAT('messages/', r._key)) RETURN {externalRecordId: r.externalRecordId, "
            "externalGroupId: r.externalGroupId, startTs: m.startTs, endTs: m.endTs, inThread: m.inThread, "
            "hasLinks: m.hasLinks, writerKind: m.writerKind, appIds: m.appIds, appNames: m.appNames}", bind_vars=params)
    else:
        rows = await w.graph.client.execute_query(
            "MATCH (r:Record {connectorId: $c, recordType: 'MESSAGE'})-[:IS_OF_TYPE]->(m:Message) "
            "WHERE coalesce(r.isDeleted, false) = false "
            "RETURN r.externalRecordId AS externalRecordId, r.externalGroupId AS externalGroupId, m.startTs AS startTs, "
            "m.endTs AS endTs, m.inThread AS inThread, m.hasLinks AS hasLinks, m.writerKind AS writerKind, "
            "m.appIds AS appIds, m.appNames AS appNames", params)
    return list(rows or [])


def _holder(rows: list[dict[str, Any]], channel: str, ts: str, thread_ts: str | None = None) -> dict[str, Any]:
    """The record holding a message: in the channel, or in the thread ``thread_ts``."""
    t = us(ts)
    for r in rows:
        ext = str(r["externalRecordId"])
        in_thread_record = ext.startswith("thread_burst_")
        if thread_ts is not None:
            if not (in_thread_record and ext.startswith(f"thread_burst_{channel}_{thread_ts}_")):
                continue
        elif in_thread_record or r.get("externalGroupId") != channel:
            continue
        if us(r.get("startTs")) <= t <= us(r.get("endTs") or r.get("startTs")):
            return r
    raise AssertionError(f"no record holds {channel} {ts} (thread {thread_ts})")


async def _group_kind(w: SlackWorld, channel: str) -> str | None:
    params = {"c": w.connector_id, "g": channel}
    if ARANGO:
        rows = await w.graph.execute_query(
            "FOR g IN recordGroups FILTER g.connectorId == @c AND g.externalGroupId == @g RETURN {k: g.channelType}",
            bind_vars=params)
    else:
        rows = await w.graph.client.execute_query(
            "MATCH (g:RecordGroup {connectorId: $c, externalGroupId: $g}) RETURN g.channelType AS k", params)
    kinds = [r["k"] for r in rows or []]
    assert len(kinds) == 1, f"{channel}: {len(kinds)} record groups"
    return kinds[0]


async def _app_messages_skipped(w: SlackWorld) -> Any:
    if ARANGO:
        rows = await w.graph.execute_query("RETURN DOCUMENT(CONCAT('apps/', @c)).appMessagesSkipped",
                                           bind_vars={"c": w.connector_id})
        return (rows or [None])[0]
    rows = await w.graph.client.execute_query("MATCH (a:App {id: $c}) RETURN a.appMessagesSkipped AS s",
                                              {"c": w.connector_id})
    return rows[0]["s"] if rows else None


@pytest.mark.integration
@pytest.mark.slack_sim
@pytest.mark.asyncio(loop_scope="session")
class TestSlackSimFields:

    async def test_tc_slsim_field_001_who_posted(self, slack_world: SlackWorld) -> None:
        w = slack_world
        w.sim.reset()
        person, app, mixed, hook = _quiet_slots(w, GENERAL, 4, 120)
        posted = {
            "person": _post(w, GENERAL, person, text="Standup notes"),
            "app": _post(w, GENERAL, app, text="Build 412 passed", app=APP_A),
            "mixed": _post(w, GENERAL, mixed, text="Deploying now"),
            "hook": _post(w, GENERAL, hook, text="Nightly export done", webhook=HOOK),
        }
        _post(w, GENERAL, mixed + 60, text="Deploy 88 finished", app=APP_B)
        assert succeeded(await w.start(reset=False))
        rows = await _messages(w)
        got = {k: _holder(rows, GENERAL, ts) for k, ts in posted.items()}
        assert (got["person"]["writerKind"], got["person"]["appIds"]) == ("HUMAN", [])
        assert (got["app"]["writerKind"], got["app"]["appIds"], got["app"]["appNames"]) == (
            "APP", [APP_A["id"]], [APP_A["name"]])
        assert (got["mixed"]["writerKind"], got["mixed"]["appIds"], got["mixed"]["appNames"]) == (
            "MIXED", [APP_B["id"]], [APP_B["name"]])
        assert (got["hook"]["writerKind"], got["hook"]["appIds"], got["hook"]["appNames"]) == (
            "APP", [HOOK["bot_id"]], [""])

    async def test_tc_slsim_field_002_in_thread(self, slack_world: SlackWorld) -> None:
        w = slack_world
        w.sim.reset()
        (start,) = _quiet_slots(w, GENERAL, 1, 4 * BURST_GAP_S)
        root = _post(w, GENERAL, start, text="Release checklist")
        reply = _post(w, GENERAL, start + 60, text="Docs are done", thread_ts=root)
        # Burst windows after its root, so no channel record of the root's could span it.
        shout = _post(w, GENERAL, start + 3 * BURST_GAP_S, text="Release is out", thread_ts=root, broadcast=True)
        assert succeeded(await w.start(reset=False))
        rows = await _messages(w)
        assert _holder(rows, GENERAL, root)["inThread"] is False
        assert _holder(rows, GENERAL, reply, thread_ts=root)["inThread"] is True
        assert _holder(rows, GENERAL, shout, thread_ts=root)["inThread"] is True
        # A reply also sent to the channel may be held in the channel too; a record of it there is still in a thread.
        try:
            in_channel = _holder(rows, GENERAL, shout)
        except AssertionError:
            in_channel = None
        assert in_channel is None or in_channel["inThread"] is True

    async def test_tc_slsim_field_003_links(self, slack_world: SlackWorld) -> None:
        w = slack_world
        w.sim.reset()
        rich, mrkdwn, attached, plain = _quiet_slots(w, GENERAL, 4, 60)
        rich_blocks = [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [
            {"type": "text", "text": "the runbook"},
            {"type": "link", "url": "https://docs.example.com/runbook", "text": "here"}]}]}]
        section = [{"type": "section", "text": {"type": "mrkdwn", "text": "see <https://wiki.example.com/oncall|on call>"}}]
        legacy = [{"fallback": "Status", "title": "Status page", "title_link": "https://status.example.com/"}]
        posted = {
            "rich": _post(w, GENERAL, rich, text="the runbook here", blocks=rich_blocks),
            "mrkdwn": _post(w, GENERAL, mrkdwn, text="see on call", blocks=section),
            "attached": _post(w, GENERAL, attached, text="status", attachments=legacy),
            "plain": _post(w, GENERAL, plain, text="no address in this one"),
        }
        assert succeeded(await w.start(reset=False))
        rows = await _messages(w)
        got = {k: _holder(rows, GENERAL, ts)["hasLinks"] for k, ts in posted.items()}
        assert got == {"rich": True, "mrkdwn": True, "attached": True, "plain": False}

    async def test_tc_slsim_field_004_channel_kind(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start())
        assert await _group_kind(w, GENERAL) == "PUBLIC"
        assert await _group_kind(w, SECRET) == "PRIVATE"

    async def test_tc_slsim_field_005_app_messages_mark(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start(index=indexing(bot_messages=False)))
        assert await _app_messages_skipped(w) is True
        assert succeeded(await w.refilter(Scope(), index=indexing(bot_messages=True)))
        assert succeeded(await w.sync(full=True))
        assert await _app_messages_skipped(w) is None
