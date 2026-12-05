# pyright: ignore-file

"""zoom_sim: the indexing settings (cases ZM-I1 to ZM-I3, ZOOM_SIM_ITS.md). The connector has no sync filters: it
offers manual indexing and one indexing filter, "Index Meeting Transcripts" (``meetings``).

ZM-I1  manual indexing: every meeting is synced (and opens for its readers) but left unindexed, until indexed on demand
ZM-I2  automatic indexing with "Index Meeting Transcripts" off: synced, not indexed
ZM-I3  automatic indexing with it on: no meeting is left unindexed by the connector
"""

from __future__ import annotations

import asyncio

import pytest

from connectors.zoom.sim_world import NOT_INDEXED, ZoomWorld, succeeded

pytestmark = [pytest.mark.integration, pytest.mark.zoom_sim, pytest.mark.asyncio(loop_scope="session")]

SYNCED = 9  # the meetings of the base account in the connector's scope (zoom_sim_access_test.py)


async def _statuses(world: ZoomWorld) -> dict[str, str]:
    return {r["recordName"]: r["indexingStatus"] for r in await world.records()}


async def test_manual_indexing_leaves_meetings_unindexed_until_asked(zoom_world: ZoomWorld) -> None:
    """ZM-I1."""
    assert succeeded(await zoom_world.start(manual_indexing=True))
    statuses = await _statuses(zoom_world)
    assert len(statuses) == SYNCED and set(statuses.values()) == {NOT_INDEXED}, statuses
    await zoom_world.assert_matches_source("manual indexing")
    record = await zoom_world.record_of("s1")
    zoom_world.client.reindex_record(record["id"])
    for _ in range(30):  # the request queues the record; its status changes when the event is handled
        after = {r["id"]: r["indexingStatus"] for r in await zoom_world.records()}
        if after[record["id"]] != NOT_INDEXED:
            break
        await asyncio.sleep(2)
    assert after[record["id"]] != NOT_INDEXED, "indexing on demand should queue the meeting"
    assert sum(s == NOT_INDEXED for s in after.values()) == SYNCED - 1, after


async def test_meetings_filter_off_syncs_without_indexing(zoom_world: ZoomWorld) -> None:
    """ZM-I2."""
    assert succeeded(await zoom_world.start(manual_indexing=False, index_meetings=False))
    statuses = await _statuses(zoom_world)
    assert len(statuses) == SYNCED and set(statuses.values()) == {NOT_INDEXED}, statuses
    await zoom_world.assert_matches_source("meetings indexing filter off")


async def test_meetings_filter_on_indexes(zoom_world: ZoomWorld) -> None:
    """ZM-I3."""
    assert succeeded(await zoom_world.start(manual_indexing=False, index_meetings=True))
    statuses = await _statuses(zoom_world)
    assert len(statuses) == SYNCED and NOT_INDEXED not in statuses.values(), statuses
