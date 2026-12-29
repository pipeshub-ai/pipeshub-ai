"""Box shares with an end date, written by the real processor into Neo4j and ArangoDB and read by the real access
check; Box is the behaviour tests' fake API. ``graph_db/postgres/test_box_share_expiry_pg.py`` runs these tests on
PostgreSQL.

Box removes a collaboration at its end date and logs no event, so the first sync after the date reads the item again
and its grant goes: a user's and a group's; while Box cannot be read, only the share whose date passed; never what
another live share still gives; and a "Shared with Me" placement left behind gives nothing. A share Box still lists
after its date grants nothing, and a later date set on it grants again.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import pytest

from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.core.base.connector.failure_notices import ReconnectRequiredError
from app.connectors.sources.box import expiry

from .test_box_events_write_path import TREE, box, collab_event, team  # noqa: F401  (box: the fixture)
from .test_box_walk_write_path import no_full_sync_retry_owed  # noqa: F401  (the autouse fixture)

if TYPE_CHECKING:
    from app.connectors.sources.box.connector import BoxConnector

pytestmark = pytest.mark.integration


class EndDates:
    """The connector's clock for end dates (``expiry.utc_now``); the event stream keeps real time."""

    def __init__(self) -> None:
        self.now = datetime.now(timezone.utc).replace(microsecond=0)

    def utc_now(self) -> datetime:
        return self.now


@pytest.fixture
def ends_clock(monkeypatch: pytest.MonkeyPatch) -> EndDates:
    clock = EndDates()
    monkeypatch.setattr(expiry, "utc_now", clock.utc_now)
    return clock


async def sync_while_box_is_down(world, connector: BoxConnector) -> None:
    """One run while Box cannot be read: it may end failed for that, and what it wrote stands."""
    with contextlib.suppress(IncompleteSyncError, ReconnectRequiredError):
        await world.sync(connector)


@pytest.mark.parametrize("grantee", ["user", "group"])
async def test_a_dated_share_ends_at_the_first_sync_after_its_date(
    box, ends_clock: EndDates, grantee: str,  # noqa: F811
) -> None:
    await team(box, "bob", "cat")
    box.api.add_group("g-eng", "Engineering", ("u-cat",))
    who, reader = ("u-bob", "bob") if grantee == "user" else ("g-eng", "cat")
    ends = ends_clock.now + timedelta(days=1)
    box.api.collaborate("fold-t", who, kind=grantee, expires_at=ends)
    connector = await box.connector()
    await box.sync(connector)
    assert await box.reads(reader, TREE) == set(TREE)
    ends_clock.now = ends + timedelta(minutes=5)
    box.api.remove_ended(ends_clock.now)

    await box.sync(connector)

    assert await box.reads(reader, TREE) == set()
    assert await box.reads("ann", TREE) == set(TREE)
    assert await box.differences(["ann", "bob", "cat"], TREE) == {}


@pytest.mark.parametrize("outage", ["collaborators 503", "user list 503"])
async def test_box_unreadable_at_the_date_takes_only_the_share_that_passed(
    box, ends_clock: EndDates, outage: str,  # noqa: F811
) -> None:
    """bob's share passed its date; cat's is live; dan's ends a week later. Box cannot be read: only bob loses Team, and
    nothing is deleted. Once Box answers, the store matches Box."""
    await team(box, "bob", "cat", "dan")
    ends = ends_clock.now + timedelta(days=1)
    box.api.collaborate("fold-t", "u-bob", expires_at=ends)
    box.api.collaborate("fold-t", "u-cat")
    box.api.collaborate("fold-t", "u-dan", expires_at=ends + timedelta(days=7))
    connector = await box.connector()
    await box.sync(connector)
    assert await box.reads("bob", TREE) == set(TREE)
    ends_clock.now = ends + timedelta(minutes=5)
    box.api.remove_ended(ends_clock.now)
    if outage == "collaborators 503":
        box.api.fail("GET", "/2.0/folders/fold-t/collaborations", 503, times=10_000)
        box.api.fail("GET", "/2.0/folders/fold-t", 503, times=10_000)
    else:
        box.api.fail("GET", "/2.0/users", 503, times=10_000)

    await sync_while_box_is_down(box, connector)

    assert await box.reads("bob", TREE) == set()
    for name in ("cat", "dan", "ann"):
        assert await box.reads(name, TREE) == set(TREE), name
    box.api.faults.clear()
    await box.sync(connector)
    assert await box.differences(["ann", "bob", "cat", "dan"], TREE) == {}


async def test_a_live_group_share_keeps_the_folder(box, ends_clock: EndDates) -> None:  # noqa: F811
    """bob's own share of Team ends; Operations, which he is in, still has Team."""
    await team(box, "bob")
    box.api.add_group("g-ops", "Operations", ("u-bob",))
    ends = ends_clock.now + timedelta(days=1)
    box.api.collaborate("fold-t", "u-bob", expires_at=ends)
    box.api.collaborate("fold-t", "g-ops", kind="group")
    connector = await box.connector()
    await box.sync(connector)
    ends_clock.now = ends + timedelta(minutes=5)
    assert box.api.remove_ended(ends_clock.now)

    await box.sync(connector)

    assert await box.reads("bob", TREE) == set(TREE)
    assert await box.differences(["ann", "bob"], TREE) == {}


async def test_shared_with_me_left_by_a_refused_sign_in_grants_nothing(
    box, ends_clock: EndDates, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """Box refuses the app's sign-in after bob's date, so no root of his is listed and his "Shared with Me" still holds
    Team. His grant goes, and the placement gives him nothing."""
    from box_behaviour_fakes import token_age

    await team(box, "bob")
    ends = ends_clock.now + timedelta(days=1)
    box.api.collaborate("fold-t", "u-bob", expires_at=ends)
    connector = await box.connector()
    await box.sync(connector)
    assert await box.reads("bob", TREE) == set(TREE)
    ends_clock.now = ends + timedelta(minutes=5)
    box.api.remove_ended(ends_clock.now)
    token_age(monkeypatch, 600)
    for token in list(box.api.valid_tokens):
        box.api.expire(token)
    box.api.fail("POST", "/oauth2/token", 400, times=10_000)

    await sync_while_box_is_down(box, connector)

    assert await box.reads("bob", TREE) == set()
    assert await box.reads("ann", TREE) == set(TREE)


async def test_a_group_share_box_still_lists_after_its_date_grants_nothing(
    box, ends_clock: EndDates,  # noqa: F811
) -> None:
    """Box removes a share at its date, at times late. Engineering's share of Team is still listed a minute, then a day,
    after its date: cat reads nothing either time. Its date moved a week on, with the event Box logs, grants again."""
    await team(box, "cat")
    box.api.add_group("g-eng", "Engineering", ("u-cat",))
    ends = ends_clock.now + timedelta(days=1)
    collab = box.api.collaborate("fold-t", "g-eng", kind="group", expires_at=ends)
    connector = await box.connector()
    await box.sync(connector)
    assert await box.reads("cat", TREE) == set(TREE)

    for after in (timedelta(minutes=1), timedelta(days=1, minutes=1)):
        ends_clock.now = ends + after
        await box.sync(connector)
        assert [c["id"] for c in box.api.collaborations["fold-t"]] == [collab]
        assert await box.reads("cat", TREE) == set(), after

    box.api.end_on(collab, ends_clock.now + timedelta(days=7))
    collab_event(box, "UPDATE_COLLABORATION_EXPIRATION", "fold-t", group="g-eng")
    await box.sync(connector)
    assert await box.reads("cat", TREE) == set(TREE)
    assert await box.differences(["ann", "cat"], TREE) == {}


async def test_a_file_share_ends_and_its_folder_share_still_reaches_it(
    box, ends_clock: EndDates,  # noqa: F811
) -> None:
    """bob has Sub, and his own dated shares of deep.txt (in Sub) and doc.txt (beside it). After the date he keeps
    deep.txt through Sub and loses doc.txt."""
    await team(box, "bob")
    ends = ends_clock.now + timedelta(days=1)
    box.api.collaborate("fold-s", "u-bob")
    box.api.collaborate("deep", "u-bob", role="editor", expires_at=ends)
    box.api.collaborate("doc", "u-bob", expires_at=ends)
    connector = await box.connector()
    await box.sync(connector)
    assert await box.reads("bob", TREE) == {"fold-s", "deep", "doc"}
    ends_clock.now = ends + timedelta(minutes=5)
    assert len(box.api.remove_ended(ends_clock.now)) == 2

    await box.sync(connector)

    assert await box.reads("bob", TREE) == {"fold-s", "deep"}
    assert await box.differences(["ann", "bob"], TREE) == {}


async def test_a_full_sync_takes_a_file_from_its_former_owner_though_its_last_share_ended_in_the_same_hour(
    box, ends_clock: EndDates,  # noqa: F811
) -> None:
    """A policy keeps Sub from the app. Within one hour ann moves it into a folder of bob's, and bob's own share of deep.txt, in it, ends,
    the last there was. An admin's full sync runs next: the file is bob's now, and ann reads it no more."""
    await team(box, "bob")
    box.api.add_folder("fold-b", "Bob's", "u-bob")
    ends = ends_clock.now + timedelta(days=1)
    box.api.collaborate("deep", "u-bob", expires_at=ends)
    everything = [*TREE, "fold-b"]
    connector = await box.connector()
    await box.sync(connector)
    box.api.fail("GET", "/2.0/folders/fold-s/items", 403, times=10_000, code="forbidden_by_policy")
    await box.sync(connector)
    assert await box.differences(["ann", "bob"], everything) == {}
    box.api.items["fold-s"].update(parent="fold-b", owner="u-bob")
    box.api.items["deep"]["owner"] = "u-bob"
    ends_clock.now = ends + timedelta(minutes=5)
    box.api.remove_ended(ends_clock.now)

    assert await box.platform_full_sync(connector)

    assert await box.differences(["ann", "bob"], everything) == {}
