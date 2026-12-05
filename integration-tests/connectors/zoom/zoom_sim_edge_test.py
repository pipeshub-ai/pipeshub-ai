# pyright: ignore-file

"""zoom_sim: paging, rate limits, faults and sign-in (cases ZM-E1 to ZM-E8, ZOOM_SIM_ITS.md). Each one ends with the
same check as the first sync: every person opens exactly what Zoom names them on.

ZM-E1  pages of one record: the users, every 30-day report window and every participants list take many pages
ZM-E2  the last page carries no next_page_token key at all (Zoom's examples send an empty one)
ZM-E3  Zoom's per-second rate limit (429 with Retry-After) on every label: the sync waits and reads everything
ZM-E4  a 429 on one user's report listing, and a 500 on the user list: the sync that hit them may miss meetings, the
       next one reads everything
ZM-E5  a 503 on one meeting's participants report: the next sync gives those participants their access. Known gap:
       the meeting is saved with the grants read so far (adds_permissions) and is not read again before a full sync
ZM-E6  a 503 on one meeting's details (alternative hosts, invitees): same gap as ZM-E5
ZM-E7  alternative hosts listed by user id, which Zoom's documentation allows ("email addresses or IDs"). Known bug:
       the connector treats each entry as an address (connector.py:1230), so they get no access
ZM-E8  the access token is revoked: the connector renews it with its refresh token and reads everything
"""

from __future__ import annotations

import re
from urllib.parse import quote

import pytest

from connectors.zoom.sim_world import ZoomWorld, fault, succeeded

pytestmark = [pytest.mark.integration, pytest.mark.zoom_sim, pytest.mark.asyncio(loop_scope="session")]


async def test_pages_of_one_record(zoom_world: ZoomWorld) -> None:
    """ZM-E1."""
    assert succeeded(await zoom_world.start(behaviours={"page_size_cap": 1}))
    calls = zoom_world.sim.stats()["calls"]
    # 13 active users, a page each, plus the empty last page's token handling and the connection test.
    assert calls.get("users", 0) >= 13 and calls.get("reportMeetingParticipants", 0) >= 20, calls
    await zoom_world.assert_matches_source("pages of one record")


async def test_last_page_without_a_token(zoom_world: ZoomWorld) -> None:
    """ZM-E2."""
    assert succeeded(await zoom_world.start(behaviours={"last_page_token": "absent", "page_size_cap": 2}))
    await zoom_world.assert_matches_source("no next_page_token on the last page")


async def test_per_second_rate_limit(zoom_world: ZoomWorld) -> None:
    """ZM-E3."""
    await zoom_world.start(behaviours={"rate_limit_qps": 1})
    stats = zoom_world.sim.stats()
    assert stats["rate_limited"] > 0, "the simulator should have answered 429 at one request a second"
    # The run that met the limit may end incomplete; the next one, under the limit no longer, must make up for it.
    zoom_world.sim.call("DELETE", "/_sim/zoom/behaviours")
    await zoom_world.sync()
    await zoom_world.assert_matches_source("after syncs under a per-second rate limit")


async def test_a_429_on_a_report_and_a_500_on_the_user_list(zoom_world: ZoomWorld) -> None:
    """ZM-E4."""
    await zoom_world.start(enable=False)
    cara = zoom_world.user_id("cara")
    zoom_world.sim.set_faults(fault(f"^/v2/report/users/{cara}/meetings$", 429, max_times=1),
                              # after_n: the connection test that enabling runs lists the users first
                              fault("^/v2/users$", 500, after_n=1, max_times=1))
    await zoom_world.enable(check=False)  # the first sync may read no user at all
    assert zoom_world.sim.faults_fired(), "the faults never fired"
    zoom_world.sim.clear_faults()
    await zoom_world.sync()
    await zoom_world.assert_matches_source("the sync after a 429 and a 500")


def _participants_path(uuid: str) -> str:
    # The client may encode the UUID once or twice; either way it is this meeting's report.
    once = quote(uuid, safe="")
    return f"^/v2/report/meetings/({re.escape(once)}|{re.escape(quote(once, safe=''))}|{re.escape(uuid)})/participants$"


@pytest.mark.xfail(strict=True, reason=(
    "Known gap: a meeting whose participants report failed is saved with the grants read so far and is not read again "
    "by an incremental sync (app/connectors/sources/zoom/connector.py:1025-1027 and :643), so its participants stay "
    "without access until a full sync"))
async def test_a_failed_participants_report_is_read_again(zoom_world: ZoomWorld) -> None:
    """ZM-E5, on review r1 (five days ago, so out of the next incremental range)."""
    await zoom_world.start(enable=False)
    zoom_world.sim.set_faults(fault(_participants_path(zoom_world.meeting("r1")["uuid"]), 503, max_times=20))
    await zoom_world.enable()
    assert zoom_world.sim.faults_fired(), "the fault never fired"
    zoom_world.sim.clear_faults()
    await zoom_world.sync()
    await zoom_world.assert_matches_source("the sync after a failed participants report")


@pytest.mark.xfail(strict=True, reason=(
    "Known gap: without a meeting's details the connector knows no alternative hosts or invitees, saves the meeting "
    "with the grants it has (app/connectors/sources/zoom/connector.py:992 and :1025-1027) and does not read it again "
    "before a full sync (:643)"))
async def test_failed_meeting_details_are_read_again(zoom_world: ZoomWorld) -> None:
    """ZM-E6, on the standup series (alternative host fay, invitee gus)."""
    await zoom_world.start(enable=False)
    number = zoom_world.sim.expected()["keys"]["standup"]
    zoom_world.sim.set_faults(fault(f"^/v2/meetings/{number}$", 503, max_times=20))
    await zoom_world.enable()
    assert zoom_world.sim.faults_fired(), "the fault never fired"
    zoom_world.sim.clear_faults()
    await zoom_world.sync()
    await zoom_world.assert_matches_source("the sync after failed meeting details")


@pytest.mark.xfail(strict=True, reason=(
    "Known bug: settings.alternative_hosts may hold user ids (Zoom: 'email addresses or IDs'); the connector grants "
    "each entry as an address (app/connectors/sources/zoom/connector.py:1230-1238), so alternative hosts listed by id "
    "get no access"))
async def test_alternative_hosts_listed_by_id(zoom_world: ZoomWorld) -> None:
    """ZM-E7."""
    assert succeeded(await zoom_world.start(behaviours={"alt_hosts_format": "id"}))
    await zoom_world.assert_matches_source("alternative hosts listed by id")


async def test_a_revoked_access_token_is_renewed(zoom_world: ZoomWorld) -> None:
    """ZM-E8."""
    assert succeeded(await zoom_world.start())
    zoom_world.ops({"op": "new_meeting_ended", "meeting": "review",
                    "instance": {"key": "r2", "days_ago": 0, "at": "00:05",
                                 "participants": [{"user": "ivy"}]}})
    zoom_world.sim.call("POST", "/_sim/zoom/tokens/revoke")
    assert succeeded(await zoom_world.sync())
    await zoom_world.assert_matches_source("the sync after the access token was revoked")
