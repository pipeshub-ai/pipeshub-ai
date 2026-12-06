# pyright: ignore-file

"""zoom_sim: who may open which meeting after a first sync (cases ZM-A1 to ZM-A3, ZOOM_SIM_ITS.md).

ZM-A1  first full sync: sixteen people (the admin as the sync account, an account admin, hosts, alternative hosts,
       invitees, participants, a webinar's host and attendees, a deactivated user, an invited one, an external
       guest, people with nothing, one past the 180 days) each open exactly the meetings the oracle names them on
ZM-A2  the scope: a meeting the host was alone in, an inactive host's, one past the 180 days and the deleted
       series' settings (its alternative host and invitee read nothing) stay out
ZM-A3  people the connector does not link (deactivated, pending, external) open nothing, though meetings name them
"""

from __future__ import annotations

import pytest

from connectors.zoom.sim_instances import email
from connectors.zoom.sim_world import ZoomWorld, succeeded

pytestmark = [pytest.mark.integration, pytest.mark.zoom_sim, pytest.mark.asyncio(loop_scope="session")]


async def test_first_sync_matches_zoom_for_every_person(zoom_world: ZoomWorld) -> None:
    """ZM-A1, ZM-A2, ZM-A3."""
    assert succeeded(await zoom_world.start())
    await zoom_world.assert_matches_source("first sync")
    report = zoom_world.last_report
    # The scope the oracle draws, spelled out: these meetings are held but not synced.
    keys = {m["key"] for m in zoom_world.sim.expected()["meetings"] if zoom_world.in_window(m)}
    assert keys == {"s1", "s2", "s3", "r1", "p1", "p2", "w1", "x1", "m1"}, keys
    for key in ("dan", "eve", "guest", "ivy", "nia", "oli"):
        assert report[email(key).split("@")[0]]["pipeshub"] == 0, (key, report)
    assert report["admin"]["pipeshub"] == 4, report  # standup s1-s3 (owner) and review r1 (participant)
    assert report[email("fay").split("@")[0]]["pipeshub"] == 4, report  # alt host of standup, not of the webinar
    assert report[email("hal").split("@")[0]]["pipeshub"] == 3, report  # s2, p2, m1; not the deleted retro
