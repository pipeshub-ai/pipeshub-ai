# pyright: ignore-file

"""zoom_sim: what a meeting record holds: its transcript, its participants and its recording link (cases ZM-C1 to
ZM-C4, ZOOM_SIM_ITS.md).

ZM-C1  streaming a record gives the transcript Zoom serves (a UUID that needs double encoding too) and a table of the
       participants; a meeting whose transcript was deleted streams none
ZM-C2  a transcript that becomes ready after the sync is streamed without another sync (the connector fetches it live)
ZM-C3  each record links the cloud recording of its own meeting, and none when that meeting has no recording.
       Known bug: the connector asks for GET /meetings/{meetingId}/recordings with the numeric id
       (connector.py:1001), which Zoom answers with the latest meeting of a recurring series, so the other meetings of
       the series get its link or none
ZM-C4  a recording moved to the trash after the sync loses its link at the next full sync, and gets it back when it
       is recovered
"""

from __future__ import annotations

import pytest

from connectors.zoom.sim_instances import email
from connectors.zoom.sim_world import ADMIN, ZoomWorld, succeeded

pytestmark = [pytest.mark.integration, pytest.mark.zoom_sim, pytest.mark.asyncio(loop_scope="session")]


async def _stream(world: ZoomWorld, key: str, who: str = ADMIN) -> dict[str, str]:
    """Streamed as a reader: PipesHub streams a record only to someone who may open it."""
    record = await world.record_of(key)
    assert record is not None, f"no record for {key}"
    return world.stream_blocks(record["id"], who)


async def test_records_stream_their_transcript_and_participants(zoom_world: ZoomWorld) -> None:
    """ZM-C1, ZM-C2."""
    assert succeeded(await zoom_world.start())
    for key, who in (("s1", ADMIN), ("s2", ADMIN), ("m1", email("cara"))):
        blocks = await _stream(zoom_world, key, who)
        assert blocks.get("Transcript") == zoom_world.sim.transcript(key), (key, blocks.get("Transcript", "")[:120])
        named = [p["name"] for p in zoom_world.meeting(key)["participants"] if p["name"]]
        assert all(n in blocks.get("Participants", "") for n in named), (key, named)
    blocks = await _stream(zoom_world, "r1")
    assert blocks.get("Transcript") == "", "a deleted transcript streams none"
    assert "Zoom IT Kim" in blocks.get("Participants", "")
    zoom_world.ops({"op": "set_transcript", "instance": "r1", "state": "ready"})
    blocks = await _stream(zoom_world, "r1")
    assert blocks.get("Transcript") == zoom_world.sim.transcript("r1"), "a transcript that became ready is streamed"


async def _links(world: ZoomWorld) -> dict[str, bool]:
    """Meeting key -> whether its record has a recording link."""
    keys = {m["uuid"]: m["key"] for m in world.sim.expected()["meetings"]}
    return {keys[r["externalRecordId"]]: bool(r.get("recordingUrl")) for r in await world.records()}


@pytest.mark.xfail(strict=True, reason=(
    "Known bug: the connector reads a meeting's recording with GET /meetings/{meetingId}/recordings and the numeric "
    "meeting id (app/connectors/sources/zoom/connector.py:1001); for a recurring series Zoom answers with the latest "
    "meeting's recording, so the others get its link (another meeting's recording) or none"))
async def test_each_record_links_its_own_recording(zoom_world: ZoomWorld) -> None:
    """ZM-C3: s1 of the standup series has a recording; the series' latest meeting (s4) has none."""
    assert succeeded(await zoom_world.start())
    links = await _links(zoom_world)
    want = {m["key"]: m["recording"] for m in zoom_world.sim.expected()["meetings"] if m["key"] in links}
    assert links == want


async def test_a_trashed_recording_loses_its_link_at_the_next_full_sync(zoom_world: ZoomWorld) -> None:
    """ZM-C4, on the one-off review meeting (r1), whose recording the connector reads right."""
    assert succeeded(await zoom_world.start())
    links = await _links(zoom_world)
    assert links["r1"] and not links["s3"], ("r1 has a recording, s3's is in the trash", links)
    zoom_world.ops({"op": "recording_trashed", "instance": "r1"})
    assert succeeded(await zoom_world.sync(full=True))
    assert not (await _links(zoom_world))["r1"], "a trashed recording keeps its link after a full sync"
    zoom_world.ops({"op": "recording_recovered", "instance": "r1"})
    assert succeeded(await zoom_world.sync(full=True))
    assert (await _links(zoom_world))["r1"], "a recovered recording should get its link back"
    await zoom_world.assert_matches_source("full sync after the recording came back")
