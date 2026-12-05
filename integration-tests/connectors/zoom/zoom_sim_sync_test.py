# pyright: ignore-file

"""zoom_sim: changes in Zoom after a first sync, incremental and full (cases ZM-S1 to ZM-S4, ZM-F1, ZM-F2;
ZOOM_SIM_ITS.md).

ZM-S1  incremental: a meeting that ended today, a new user's meeting from yesterday and a deactivated host made
       active again (his meeting appears, and he opens what he is named on) reach PipesHub in one sync
ZM-S2  incremental: series settings changed after the meetings were synced (an alternative host replaced) reach the
       meetings already synced. Known gap: the connector reads a user's meetings again only from the day before its
       last sync (connector.py:643), so the old meetings keep the grants they had
ZM-S3  incremental: a host deactivated and a role changed. The deactivated host's meetings stay until a full sync
       (Zoom lists active users only); roles change nothing (PipesHub grants by meeting)
ZM-F1  full sync after the series settings changed and a series was deleted: the grants follow (granted, revoked),
       the record ids stay the same
ZM-F2  full sync picks up a meeting the incremental sync could not see (it ended before the incremental range) and
       takes every grant off the meetings of a host deactivated since
"""

from __future__ import annotations

import pytest

from connectors.zoom.sim_instances import email
from connectors.zoom.sim_world import ZoomWorld, succeeded

pytestmark = [pytest.mark.integration, pytest.mark.zoom_sim, pytest.mark.asyncio(loop_scope="session")]


async def _ids(world: ZoomWorld) -> dict[str, str]:
    return {r["externalRecordId"]: r["id"] for r in await world.records()}


async def test_incremental_sync_adds_new_meetings_and_a_reactivated_host(zoom_world: ZoomWorld) -> None:
    """ZM-S1."""
    assert succeeded(await zoom_world.start())
    zoom_world.ops(
        {"op": "new_meeting_ended", "meeting": "review",
         "instance": {"key": "r2", "days_ago": 0, "at": "00:05", "participants": [{"user": "ivy"}, {"user": "kim"}]}},
        {"op": "add_user", "user": {"key": "pam", "email": "zoomit-pam@simcorp.example.com", "first_name": "Pam",
                                    "created_days_ago": 30}},
        {"op": "new_meeting_ended", "new_meeting": {"key": "late", "host": "pam", "topic": "Zoom IT late", "type": 2},
         "instance": {"key": "l1", "days_ago": 1, "participants": [{"user": "bob"}]}},
        {"op": "user_activated", "user": "dan"},
    )
    assert succeeded(await zoom_world.sync())
    await zoom_world.assert_matches_source("incremental sync after new meetings and a reactivated host")
    report = zoom_world.last_report
    assert report[email("ivy").split("@")[0]]["pipeshub"] == 1, report
    assert report[email("dan").split("@")[0]]["pipeshub"] == 3, report  # p1, p2 and his own g1


@pytest.mark.xfail(strict=True, reason=(
    "Known gap: an incremental sync lists a user's meetings again only from the day before the last sync "
    "(app/connectors/sources/zoom/connector.py:643), so a change to a series' alternative hosts or invitees after its "
    "meetings were synced never reaches those meetings until a full sync"))
async def test_incremental_sync_follows_changed_series_settings(zoom_world: ZoomWorld) -> None:
    """ZM-S2."""
    assert succeeded(await zoom_world.start())
    zoom_world.ops({"op": "set_alt_hosts", "meeting": "planning", "users": ["ivy"]},
                   {"op": "add_invitee", "meeting": "review", "email": email("oli")})
    assert succeeded(await zoom_world.sync())
    await zoom_world.assert_matches_source("incremental sync after the series settings changed")


async def test_incremental_sync_keeps_a_deactivated_hosts_meetings_and_ignores_roles(zoom_world: ZoomWorld) -> None:
    """ZM-S3."""
    assert succeeded(await zoom_world.start())
    zoom_world.ops({"op": "user_deactivated", "user": "bob"}, {"op": "set_role", "user": "lea", "role": "admin"},
                   {"op": "set_role", "user": "cara", "role": "owner"})
    assert succeeded(await zoom_world.sync())
    m1 = zoom_world.meeting("m1")
    assert not m1["synced"], "a deactivated host's meeting is out of the oracle's scope"

    def kept_m1(p: dict) -> bool:
        # Zoom lists active users only, so an incremental sync cannot tell a deactivated host from an unchanged one.
        return p["type"] == "STALE" and p["meeting"] == "m1"

    allowed = await zoom_world.assert_matches_source("incremental sync after a deactivation and role changes",
                                                     allow=kept_m1)
    assert allowed, "the deactivated host's meeting should still be there after an incremental sync"


async def test_full_sync_follows_changed_and_deleted_series(zoom_world: ZoomWorld) -> None:
    """ZM-F1."""
    assert succeeded(await zoom_world.start())
    before = await _ids(zoom_world)
    zoom_world.ops({"op": "set_alt_hosts", "meeting": "planning", "users": ["ivy"]},
                   {"op": "add_invitee", "meeting": "review", "email": email("oli")},
                   {"op": "meeting_deleted", "meeting": "standup"})
    assert succeeded(await zoom_world.sync(full=True))
    await zoom_world.assert_matches_source("full sync after the series settings changed and standup was deleted")
    report = zoom_world.last_report
    assert report[email("lea").split("@")[0]]["pipeshub"] == 1, report  # m1 only: no longer planning's alt host
    assert report[email("ivy").split("@")[0]]["pipeshub"] == 2, report  # p1, p2
    assert report[email("gus").split("@")[0]]["pipeshub"] == 1, report  # m1: no longer standup's invitee
    assert report[email("oli").split("@")[0]]["pipeshub"] == 1, report  # r1: a new invitee of review
    after = await _ids(zoom_world)
    assert {k: v for k, v in after.items() if k in before} == {k: v for k, v in before.items() if k in after}, (
        "a full sync must keep the record ids")
    assert set(before) == set(after), (set(before) ^ set(after))


async def test_full_sync_picks_up_an_unseen_meeting_and_drops_a_deactivated_hosts(zoom_world: ZoomWorld) -> None:
    """ZM-F2."""
    assert succeeded(await zoom_world.start())
    before = await _ids(zoom_world)
    zoom_world.ops(
        {"op": "new_meeting_ended", "meeting": "planning",
         "instance": {"key": "p3", "days_ago": 30, "participants": [{"user": "ivy"}]}},
        {"op": "user_deactivated", "user": "max"},
    )
    assert succeeded(await zoom_world.sync())
    p3 = zoom_world.meeting("p3")

    def unseen(p: dict) -> bool:
        # Before the incremental range, and a deactivated host's meeting: both wait for the full sync.
        return (p["type"] == "MISSING" and p["meeting"] == "p3") or (p["type"] == "STALE" and p["meeting"] == "x1")

    allowed = await zoom_world.assert_matches_source("incremental sync", allow=unseen)
    assert any(p["type"] == "MISSING" for p in allowed), "an incremental sync should not have seen p3"
    assert succeeded(await zoom_world.sync(full=True))

    def dropped_x1(p: dict) -> bool:
        # A full sync takes the grants off what it did not see and keeps the record (full_sync_unlink.py): nobody
        # opens it any more.
        return p["type"] == "ORPHAN" and p["meeting"] == "x1"

    await zoom_world.assert_matches_source("full sync", allow=dropped_x1)
    after = await _ids(zoom_world)
    assert p3["uuid"] in after, "the full sync should have picked up p3"
    assert {k: after[k] for k in before if k in after} == {k: before[k] for k in before if k in after}
