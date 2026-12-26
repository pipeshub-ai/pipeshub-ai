# pyright: ignore-file

"""
Slack on the simulator – sync filters and indexing filters
==========================================================

  TC-SLSIM-FILT-001  Channel filter "in": only those channels arrive; changed to "not in" one of them, its records
                     leave and the others arrive
  TC-SLSIM-FILT-002  Channel types "public" only: no private channel arrives; widened to both, the private ones do
  TC-SLSIM-FILT-003  Sync window: a message older than the default 30 days stays out; widened to 60 days, it arrives
  TC-SLSIM-IDX-001   Index Messages off: channel messages are synced but not indexed; threads and files are indexed
  TC-SLSIM-IDX-002   Index Threads off: thread records are synced but not indexed; channel messages are indexed
  TC-SLSIM-IDX-003   Index Files off: files are synced but not indexed
  TC-SLSIM-IDX-004   Index Bot Messages off: bot posts are still synced (a record holds each of them)
  TC-SLSIM-IDX-005   Manual indexing: nothing is indexed until a record is indexed on demand, and then only it
"""

import asyncio
import time

import pytest
from connectors.slack.sim_world import (
    Scope,
    SlackWorld,
    channel_filter,
    indexing,
    place_of,
    succeeded,
    types_filter,
    window_filter,
)

GENERAL, RANDOM, SECRET, ENG = "C0000001", "C0000002", "C0000003", "C0000004"
OFF = "AUTO_INDEX_OFF"


def _status_by_kind(records: list[dict]) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {"channel": set(), "thread": set(), "file": set()}
    for r in records:
        kind = "file" if r["recordType"] == "FILE" else "thread" if len(place_of(r)) == 2 else "channel"
        out[kind].add(str(r.get("indexingStatus")))
    return out


@pytest.mark.integration
@pytest.mark.slack_sim
@pytest.mark.asyncio(loop_scope="session")
class TestSlackSimFilters:

    async def test_tc_slsim_filt_001_channel_filter(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start(sync=channel_filter("in", [GENERAL, SECRET]),
                                       scope=Scope(include={GENERAL, SECRET})))
        await w.assert_matches_source("with only general and secret-plans included")
        assert succeeded(await w.refilter(Scope(exclude={GENERAL}), sync=channel_filter("not_in", [GENERAL])))
        await w.assert_matches_source("after the filter changed to everything but general")

    async def test_tc_slsim_filt_002_channel_types(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start(sync=types_filter(["public_channel"]), scope=Scope(types={"public_channel"})))
        await w.assert_matches_source("with public channels only")
        both = {"public_channel", "private_channel"}
        assert succeeded(await w.refilter(Scope(types=both), sync=types_filter(both)))
        await w.assert_matches_source("after private channels were added to the filter")

    async def test_tc_slsim_filt_003_sync_window(self, slack_world: SlackWorld) -> None:
        w = slack_world
        w.sim.reset()
        poster = w.sim.expected()["channels"][RANDOM]["members"][0]
        w.ops({"op": "post", "channel": RANDOM, "user": poster, "text": "Forty days old", "at": time.time() - 40 * 86400})
        assert succeeded(await w.start(reset=False))
        await w.assert_matches_source("with the default 30-day window")
        since = time.time() - 60 * 86400
        assert succeeded(await w.refilter(Scope(oldest_s=since), sync=window_filter(since)))
        await w.assert_matches_source("after the window was widened to 60 days")

    async def test_tc_slsim_idx_001_messages_not_indexed(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start(index=indexing(messages=False)))
        await w.assert_matches_source("with Index Messages off")
        st = _status_by_kind(await w.records())
        assert st["channel"] == {OFF}, f"channel messages: {st['channel']}"
        assert OFF not in st["thread"] | st["file"], f"threads and files must be indexed: {st}"

    async def test_tc_slsim_idx_002_threads_not_indexed(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start(index=indexing(threads=False)))
        await w.assert_matches_source("with Index Threads off")
        st = _status_by_kind(await w.records())
        assert st["thread"] == {OFF}, f"thread records: {st['thread']}"
        assert OFF not in st["channel"] | st["file"], f"channel messages and files must be indexed: {st}"

    async def test_tc_slsim_idx_003_files_not_indexed(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start(index=indexing(files=False)))
        await w.assert_matches_source("with Index Files off")
        st = _status_by_kind(await w.records())
        assert st["file"] == {OFF}, f"file records: {st['file']}"
        assert OFF not in st["channel"] | st["thread"], f"messages must be indexed: {st}"

    async def test_tc_slsim_idx_004_bot_messages_not_indexed(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start(index=indexing(bot_messages=False)))
        await w.assert_matches_source("with Index Bot Messages off")

    async def test_tc_slsim_idx_005_manual_indexing(self, slack_world: SlackWorld) -> None:
        w = slack_world
        assert succeeded(await w.start(index=indexing(enable_manual_sync=True)))
        await w.assert_matches_source("with manual indexing")
        records = await w.records()
        assert {r.get("indexingStatus") for r in records} == {OFF}, "manual indexing indexed something on its own"
        chosen = next(r for r in records if r["recordType"] == "MESSAGE")
        w.client.reindex_record(chosen["id"])
        deadline = time.monotonic() + 120
        while True:
            now = {r["id"]: r.get("indexingStatus") for r in await w.records()}
            if now[chosen["id"]] != OFF or time.monotonic() > deadline:
                break
            await asyncio.sleep(5)
        assert now[chosen["id"]] != OFF, "the record indexed on demand was never queued"
        others = {s for rid, s in now.items() if rid != chosen["id"]}
        assert others == {OFF}, f"indexing one record indexed others: {others}"
