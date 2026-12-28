"""A Box share with an end date, against a fake Box API with the real SDK: access in PipesHub ends at the first sync
after the date, with no walk.

Box removes a collaboration at its ``expires_at`` ("At this date, the collaboration will be automatically removed from
the item": https://developer.box.com/reference/post-collaborations/) and logs no event then. Its admin events have
``COLLABORATION_EXPIRATION`` ("Set collaborator expiration") and ``UPDATE_COLLABORATION_EXPIRATION`` ("Extend
collaborator expiration") for a date set or moved:
https://developer.box.com/guides/events/enterprise-events/for-enterprise/

Each test runs a full sync before the date, then moves the connector's clock (``expiry.utc_now``) past it and has the
fake do what Box does there (``remove_ended``), unless the test is about Box being behind.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from box_behaviour_fakes import ROOT_ID, FakeBoxApi, ready_connector, token_age
from box_expiry_worlds import (
    ALICE,
    ALICE_EMAIL,
    BOB,
    BOB_EMAIL,
    CAROL,
    CAROL_EMAIL,
    DAN,
    DAN_EMAIL,
    FAULTED_RUN,
    MARKS,
    PROJECT,
    Clock,
    collab_event,
    expiry_event,
    failing,
    item_reads,
    mini,
    notices,
    run,
    seed,
    store_of,
    synced,
)
from box_expiry_worlds import pending as pending_in
from box_expiry_worlds import scheduled as scheduled_in
from box_walk_worlds import platform_full_sync_ends as platform_full_sync

from app.connectors.core.base.connector import connector_service
from app.connectors.sources.box import expiry
from tests.support.log_capture import logged_line

TEAM = {"f-team", "doc-team"}
LISTED_PAST_END = "Box still lists shares past their end date"


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(expiry, "utc_now", clock.utc_now)
    return clock


def scheduled(checkpoints) -> dict:
    return scheduled_in(checkpoints.kv)


def pending(checkpoints) -> dict:
    return pending_in(checkpoints.kv)


def group_event(api: FakeBoxApi, event_type: str, collab_id: str, role: str = "viewer") -> None:
    """A change to Engineering's share of Team, as Box logs it."""
    api.add_event(event_type, {"type": "collaboration", "id": collab_id, "role": role,
                               "item": {"type": "folder", "id": "f-team"},
                               "accessible_by": {"type": "group", "id": "g-eng", "name": api.groups["g-eng"]["name"]}},
                  created_by=mini(api, ALICE), additional_details={"role": role})


class TestTheShareEnds:
    async def test_a_folder_share_takes_the_folder_and_everything_under_it_at_the_first_sync_after_its_date(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        seed(box_api, db)
        ends = clock.now + timedelta(days=3)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        assert PROJECT <= db.readable(BOB_EMAIL)
        assert scheduled(checkpoints) == {"f-proj": [[int(ends.timestamp()), "USER", BOB]]}
        clock.now = ends + timedelta(minutes=5)
        assert box_api.remove_ended(clock.now) == ["collab-1"]
        assert box_api.events == []
        since = len(box_api.requests)

        await connector.run_sync()

        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert PROJECT <= db.readable(ALICE_EMAIL)
        # One read of the folder, as its owner, and one listing of Bob's root for his "Shared with Me": no walk.
        assert item_reads(box_api, since) == [
            ("/2.0/folders/f-proj", ALICE), ("/2.0/folders/f-proj/collaborations", ALICE),
            (f"/2.0/folders/{ROOT_ID}/items", BOB),
        ]
        assert "0S:bob@acme.test" not in db.shared_links.get("f-proj", set())
        assert scheduled(checkpoints) == {}
        assert pending(checkpoints) == {}
        assert checkpoints.cursor()["cursor"] == box_api.stream_head

    async def test_a_file_share_takes_the_file(self, box_api, db, checkpoints, clock) -> None:
        seed(box_api, db)
        ends = clock.now + timedelta(hours=8)
        box_api.collaborate("doc-top", BOB, role="editor", expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        assert "doc-top" in db.readable(BOB_EMAIL)
        clock.now = ends + timedelta(seconds=1)
        box_api.remove_ended(clock.now)
        since = len(box_api.requests)

        await connector.run_sync()

        assert "doc-top" not in db.readable(BOB_EMAIL)
        assert "doc-top" in db.readable(ALICE_EMAIL)
        assert [p for p, _ in item_reads(box_api, since) if "doc-top" in p] == [
            "/2.0/files/doc-top", "/2.0/files/doc-top/collaborations",
        ]

    async def test_a_group_share_takes_the_folder_from_the_groups_members(self, box_api, db, checkpoints, clock) -> None:
        seed(box_api, db)
        ends = clock.now + timedelta(days=1)
        box_api.collaborate("f-team", "g-eng", kind="group", expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        assert {"f-team", "doc-team"} <= db.readable(CAROL_EMAIL)
        assert scheduled(checkpoints) == {"f-team": [[int(ends.timestamp()), "GROUP", "g-eng"]]}
        clock.now = ends + timedelta(minutes=1)
        box_api.remove_ended(clock.now)
        since = len(box_api.requests)

        await connector.run_sync()

        assert db.readable(CAROL_EMAIL) & {"f-team", "doc-team"} == set()
        assert item_reads(box_api, since) == [
            ("/2.0/folders/f-team", ALICE), ("/2.0/folders/f-team/collaborations", ALICE),
        ]

    async def test_a_group_share_box_removes_late_does_not_come_back(self, box_api, db, checkpoints, clock) -> None:
        """A share Box still lists after its date grants nothing, a group's as a user's (Box's API: removed at the date;
        its help page: auto-expiration does not apply to groups). Box lists it a day on, then drops it silently: the
        group's members never read the folder again, and nothing more is read for it. A change to the share in Box (here
        its date moved later) reads the item again, and a date still ahead grants."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=1)
        box_api.collaborate("f-team", "g-eng", kind="group", expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        clock.now = ends + timedelta(minutes=1)
        await connector.run_sync()
        assert db.readable(CAROL_EMAIL) & {"f-team", "doc-team"} == set()
        assert scheduled(checkpoints) == {}
        clock.now = ends + timedelta(days=1, minutes=1)
        since = len(box_api.requests)
        await connector.run_sync()
        assert db.readable(CAROL_EMAIL) & {"f-team", "doc-team"} == set()
        assert item_reads(box_api, since) == []
        box_api.collaborations["f-team"] = []
        for _ in range(3):
            clock.now += timedelta(hours=1)
            await connector.run_sync()
        assert db.readable(CAROL_EMAIL) & {"f-team", "doc-team"} == set()

        again = box_api.collaborate("f-team", "g-eng", kind="group", expires_at=clock.now + timedelta(days=5))
        expiry_event(box_api, "UPDATE_COLLABORATION_EXPIRATION", "f-team", again, CAROL)
        clock.now += timedelta(hours=1)
        await connector.run_sync()
        assert {"f-team", "doc-team"} <= db.readable(CAROL_EMAIL)

    @staticmethod
    async def listed_past_its_date(box_api, db, checkpoints, clock) -> tuple[Any, str]:
        """Engineering's share of Team has passed its date and Box still lists it: Carol no longer reads Team."""
        seed(box_api, db)
        box_api.resolves_groups = True
        ends = clock.now + timedelta(days=1)
        collab = box_api.collaborate("f-team", "g-eng", kind="group", expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        assert TEAM <= db.readable(CAROL_EMAIL)
        clock.now = ends + timedelta(minutes=5)
        await connector.run_sync()
        assert [c["id"] for c in box_api.collaborations["f-team"]] == [collab]
        assert db.readable(CAROL_EMAIL) & TEAM == set()
        clock.now += timedelta(hours=1)
        return connector, collab

    @pytest.mark.parametrize("change", ["its date moved later", "its date removed", "removed and invited again"])
    async def test_a_group_share_listed_past_its_date_comes_back_with_a_later_date_no_date_or_a_new_share(
        self, box_api, db, checkpoints, clock, change,
    ) -> None:
        connector, collab = await self.listed_past_its_date(box_api, db, checkpoints, clock)
        if change == "removed and invited again":
            box_api.collaborations["f-team"] = []
            group_event(box_api, "COLLABORATION_REMOVE", collab)
            again = box_api.collaborate("f-team", "g-eng", kind="group")
            group_event(box_api, "COLLABORATION_INVITE", again)
        else:
            box_api.end_on(collab, clock.now + timedelta(days=10) if change == "its date moved later" else None)
            group_event(box_api, "UPDATE_COLLABORATION_EXPIRATION", collab)

        await connector.run_sync()

        assert TEAM <= db.readable(CAROL_EMAIL)

    async def test_a_group_share_listed_past_its_date_stays_ended_while_that_date_stands(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """Another role leaves the date as it was: the folder is read for the event, and a full sync reads it after,
        and neither gives the share back."""
        connector, collab = await self.listed_past_its_date(box_api, db, checkpoints, clock)
        box_api.collaborations["f-team"][0]["role"] = "editor"
        group_event(box_api, "COLLABORATION_ROLE_CHANGE", collab, "editor")
        since = len(box_api.requests)
        await connector.run_sync()
        assert ("/2.0/folders/f-team/collaborations", ALICE) in item_reads(box_api, since)
        assert db.readable(CAROL_EMAIL) & TEAM == set()
        since = len(box_api.requests)

        await platform_full_sync(connector, checkpoints, db)

        assert ("/2.0/folders/f-team/collaborations", ALICE) in item_reads(box_api, since)
        assert db.readable(CAROL_EMAIL) & TEAM == set()

    async def test_a_date_removed_with_no_event_gives_the_share_back_at_the_items_next_read(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """Nothing tells an ordinary sync that the date is gone, so it does not read the folder. A full sync does."""
        connector, collab = await self.listed_past_its_date(box_api, db, checkpoints, clock)
        box_api.end_on(collab, None)
        since = len(box_api.requests)
        await connector.run_sync()
        assert item_reads(box_api, since) == []
        assert db.readable(CAROL_EMAIL) & TEAM == set()

        await platform_full_sync(connector, checkpoints, db)

        assert TEAM <= db.readable(CAROL_EMAIL)

    async def test_shares_box_lists_past_their_date_are_counted_and_told_once_a_backoff_window(
        self, box_api, db, checkpoints, clock, caplog, monkeypatch,
    ) -> None:
        """Three shares pass their date and Box goes on listing them. The run that reads their items counts them and
        tells the owner once, not once an item. A run an hour later reads nothing, and says nothing. Later runs that
        read one of the items again count it, and tell the owner again only once the platform's backoff window has
        passed: the notice's words are the same whatever the count."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=1)
        collab = box_api.collaborate("f-team", "g-eng", kind="group", expires_at=ends)
        box_api.collaborate("f-proj", "g-eng", kind="group", expires_at=ends)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        broker = SimpleNamespace(publish_notification=AsyncMock(return_value=True))
        connector._notification_service = broker
        told_at = [1_800_000_000_000]
        monkeypatch.setattr(connector_service, "get_epoch_timestamp_in_ms", lambda: told_at[0])
        caplog.set_level("INFO", logger="test.box")

        async def a_run() -> tuple[list[tuple[int, int, list[str]]], int]:
            """What the run counted (items, shares, which items), and the notices about it sent so far."""
            caplog.clear()
            await connector.run_sync()
            await asyncio.gather(*connector._background_tasks)
            counted = [
                (r.items, r.shares, r.item_ids) for r in caplog.records
                if (r.levelno, r.getMessage()) == (logging.INFO, "box.expiry.listed_past_end")
            ]
            sent = [c.kwargs for c in broker.publish_notification.await_args_list]
            assert {n["title"] for n in sent} <= {connector._notification_title(LISTED_PAST_END)}
            return counted, len(sent)

        def role_change(role: str) -> None:
            box_api.collaborations["f-team"][0]["role"] = role
            group_event(box_api, "COLLABORATION_ROLE_CHANGE", collab, role)

        clock.now = ends + timedelta(minutes=5)
        assert await a_run() == ([(2, 3, ["f-proj", "f-team"])], 1)
        assert await a_run() == ([], 1)
        role_change("editor")
        told_at[0] += connector_service.INITIAL_NOTIFICATION_BACKOFF - 1
        assert await a_run() == ([(1, 1, ["f-team"])], 1)
        role_change("viewer")
        told_at[0] += 1
        assert await a_run() == ([(1, 1, ["f-team"])], 2)
        assert db.readable(CAROL_EMAIL) & (TEAM | PROJECT) == set()

    async def test_a_share_box_removed_at_its_date_is_not_told_as_listed_past_it(self, box_api, db, checkpoints, clock) -> None:
        seed(box_api, db)
        ends = clock.now + timedelta(days=1)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        box_api.collaborate("f-proj", CAROL, expires_at=ends + timedelta(days=5))
        connector = await synced(box_api, db, checkpoints)
        connector.notify = AsyncMock()
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        await connector.run_sync()

        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert PROJECT <= db.readable(CAROL_EMAIL)
        assert notices(connector, LISTED_PAST_END) == []

    @pytest.mark.parametrize("kind", ["user", "group"])
    async def test_a_date_already_passed_at_the_first_read_grants_nothing(self, box_api, db, checkpoints, clock, kind) -> None:
        """Box is behind its own date when the connector first reads the item: the collaboration is still listed an
        hour after its date. The first full sync grants nothing for it, and keeps no date for it."""
        seed(box_api, db)
        past = clock.now - timedelta(hours=1)
        if kind == "user":
            box_api.collaborate("f-proj", BOB, expires_at=past)
        else:
            box_api.collaborate("f-proj", "g-eng", kind="group", expires_at=past)

        await synced(box_api, db, checkpoints)

        assert db.readable(BOB_EMAIL if kind == "user" else CAROL_EMAIL) & PROJECT == set()
        assert PROJECT <= db.readable(ALICE_EMAIL)
        assert scheduled(checkpoints) == {}

    async def test_only_the_share_that_ended_goes(self, box_api, db, checkpoints, clock) -> None:
        seed(box_api, db)
        ends = clock.now + timedelta(days=2)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        box_api.collaborate("f-proj", CAROL)
        box_api.collaborate("doc-top", BOB, expires_at=ends + timedelta(days=5))
        connector = await synced(box_api, db, checkpoints)
        clock.now = ends + timedelta(minutes=1)
        box_api.remove_ended(clock.now)

        await connector.run_sync()

        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert "doc-top" in db.readable(BOB_EMAIL)
        assert PROJECT <= db.readable(CAROL_EMAIL)
        assert scheduled(checkpoints) == {"doc-top": [[int((ends + timedelta(days=5)).timestamp()), "USER", BOB]]}

    async def test_a_list_that_still_shows_a_share_past_its_date_does_not_keep_it(self, box_api, db, checkpoints, clock) -> None:
        """Box behind its own date: the collaboration is still listed, and the item still at Bob's root."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=3)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        assert "0S:bob@acme.test" in db.shared_links["f-proj"]
        clock.now = ends + timedelta(minutes=5)

        await connector.run_sync()

        assert box_api.collaborations["f-proj"][0]["expires_at"] is not None
        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert "0S:bob@acme.test" not in db.shared_links["f-proj"]

    async def test_a_full_sync_after_the_date_takes_a_share_box_still_lists(self, box_api, db, checkpoints, clock) -> None:
        """The run after the date walks Box (the stream position is two weeks old, past what Box keeps), and Box still
        lists the share: only its date takes it, as a walk alone would write it again."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=3)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        clock.now = ends + timedelta(minutes=5)
        checkpoints.cursor()["cursor_updated_at"] = int((datetime.now(timezone.utc) - timedelta(days=15)).timestamp() * 1000)
        walked = len(box_api.requests)

        await connector.run_sync()

        assert (f"/2.0/folders/{ROOT_ID}/items", ALICE) in item_reads(box_api, walked)
        assert box_api.collaborations["f-proj"][0]["expires_at"] is not None
        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert PROJECT <= db.readable(ALICE_EMAIL)
        assert scheduled(checkpoints) == {}

    async def test_a_share_past_its_date_grants_nothing_while_the_full_sync_walks(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """The run after the date is a full sync, which can walk for hours. At its first read of Alice's root Bob
        already reads nothing of the folder: a passed date is acted on before any step of the walk."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=3)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        assert PROJECT <= db.readable(BOB_EMAIL)
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        checkpoints.cursor()["cursor_updated_at"] = int((datetime.now(timezone.utc) - timedelta(days=15)).timestamp() * 1000)
        at_the_first_read: list[set[str]] = []
        box_api.flip(f"/2.0/folders/{ROOT_ID}/items", ALICE, lambda: at_the_first_read.append(db.readable(BOB_EMAIL) & PROJECT))

        await connector.run_sync()

        assert at_the_first_read == [set()]
        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert PROJECT <= db.readable(ALICE_EMAIL)

    @pytest.mark.parametrize("case", ["a live group share on the item", "a share on its parent", "a share on a child"])
    async def test_a_live_share_elsewhere_keeps_what_it_gives(self, box_api, db, checkpoints, clock, case) -> None:
        """Bob's dated share passes; a live share of his elsewhere still gives him what it reaches, and only that."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=1)
        if case == "a live group share on the item":
            box_api.collaborate("f-proj", BOB, expires_at=ends)
            box_api.collaborate("f-proj", "g-ops", kind="group")
        elif case == "a share on its parent":
            box_api.collaborate("f-proj", BOB)
            box_api.collaborate("f-sub", BOB, role="editor", expires_at=ends)
        else:
            box_api.collaborate("f-proj", BOB, expires_at=ends)
            box_api.collaborate("doc-in", BOB)
        connector = await synced(box_api, db, checkpoints)
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        await connector.run_sync()

        if case == "a live group share on the item":
            assert PROJECT <= db.readable(BOB_EMAIL)
            assert BOB_EMAIL not in db.access("f-proj")
        elif case == "a share on its parent":
            assert PROJECT <= db.readable(BOB_EMAIL)
            assert BOB_EMAIL not in db.access("f-sub")
        else:
            assert db.readable(BOB_EMAIL) & PROJECT == {"doc-in"}

    async def test_shared_with_me_keeps_an_item_a_live_group_share_still_shows(self, box_api, db, checkpoints, clock) -> None:
        """Bob's own share passes its date; his group's share of the same folder is live, so Box still lists the folder
        at his root, and his "Shared with Me" keeps it."""
        seed(box_api, db)
        box_api.resolves_groups = True
        ends = clock.now + timedelta(days=1)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        box_api.collaborate("f-proj", "g-ops", kind="group")
        connector = await synced(box_api, db, checkpoints)
        assert f"0S:{BOB_EMAIL}" in db.shared_links.get("f-proj", set())
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        await connector.run_sync()

        assert PROJECT <= db.readable(BOB_EMAIL)
        assert f"0S:{BOB_EMAIL}" in db.shared_links.get("f-proj", set())

    async def test_an_external_collaborators_grant_goes_at_the_read_after_the_date(self, box_api, db, checkpoints, clock) -> None:
        """A collaborator from outside the company, known by address only (no PipesHub account linked)."""
        seed(box_api, db)
        box_api.add_user("u-ext", "ext@partner.test", "Ext")
        box_api.external_users.add("u-ext")
        ends = clock.now + timedelta(days=1)
        box_api.collaborate("f-proj", "u-ext", expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        assert "ext@partner.test" in db.access("f-proj")
        assert scheduled(checkpoints) == {"f-proj": [[int(ends.timestamp()), "USER", "u-ext"]]}
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        await connector.run_sync()

        assert "ext@partner.test" not in db.access("f-proj")
        assert scheduled(checkpoints) == {}


class TestTheDateMovesFirst:
    async def test_a_date_moved_later_and_synced_before_it_passed_takes_nothing_then_ends_at_the_new_date(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        seed(box_api, db)
        ends = clock.now + timedelta(days=3)
        collab = box_api.collaborate("f-proj", BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        later = ends + timedelta(days=30)
        box_api.end_on(collab, later)
        expiry_event(box_api, "UPDATE_COLLABORATION_EXPIRATION", "f-proj", collab, BOB)
        clock.now = ends - timedelta(hours=1)
        await connector.run_sync()
        assert scheduled(checkpoints) == {"f-proj": [[int(later.timestamp()), "USER", BOB]]}
        clock.now = ends + timedelta(minutes=5)
        assert box_api.remove_ended(clock.now) == []
        since = len(box_api.requests)

        await connector.run_sync()

        assert PROJECT <= db.readable(BOB_EMAIL)
        assert db.removed_principals == []
        assert item_reads(box_api, since) == []
        clock.now = later + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        await connector.run_sync()
        assert db.readable(BOB_EMAIL) & PROJECT == set()

    async def test_a_date_moved_earlier_with_its_event_ends_at_the_new_date(self, box_api, db, checkpoints, clock) -> None:
        """Bob's share ends in 30 days; Alice moves it to tomorrow and Box logs ``UPDATE_COLLABORATION_EXPIRATION``: the
        event reads the folder again, and the share ends tomorrow."""
        seed(box_api, db)
        collab = box_api.collaborate("f-proj", BOB, expires_at=clock.now + timedelta(days=30))
        connector = await synced(box_api, db, checkpoints)
        sooner = clock.now + timedelta(days=1)
        box_api.end_on(collab, sooner)
        expiry_event(box_api, "UPDATE_COLLABORATION_EXPIRATION", "f-proj", collab, BOB)
        clock.now += timedelta(hours=1)
        since = len(box_api.requests)
        await connector.run_sync()
        assert ("/2.0/folders/f-proj/collaborations", ALICE) in item_reads(box_api, since)
        assert scheduled(checkpoints) == {"f-proj": [[int(sooner.timestamp()), "USER", BOB]]}
        assert PROJECT <= db.readable(BOB_EMAIL)
        clock.now = sooner + timedelta(minutes=5)
        assert box_api.remove_ended(clock.now) == [collab]

        await connector.run_sync()

        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert PROJECT <= db.readable(ALICE_EMAIL)

    @pytest.mark.xfail(strict=True, reason=(
        "Known limit: a date moved earlier that Box logs no event for is learned only at the item's next read, at the "
        "latest its old date. Box logs UPDATE_COLLABORATION_EXPIRATION for a moved date, which reads it again."))
    async def test_a_date_moved_earlier_with_no_event_ends_at_the_new_date(self, box_api, db, checkpoints, clock) -> None:
        seed(box_api, db)
        collab = box_api.collaborate("f-proj", BOB, expires_at=clock.now + timedelta(days=30))
        connector = await synced(box_api, db, checkpoints)
        sooner = clock.now + timedelta(days=1)
        box_api.end_on(collab, sooner)
        clock.now = sooner + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        await connector.run_sync()

        assert db.readable(BOB_EMAIL) & PROJECT == set()

    @pytest.mark.parametrize("event", [None, "UPDATE_COLLABORATION_EXPIRATION"], ids=["no-event", "with-its-event"])
    @pytest.mark.parametrize("moved_to", ["later", "none"])
    async def test_a_date_moved_or_removed_but_not_synced_before_the_old_date_takes_nothing(
        self, box_api, db, checkpoints, clock, event, moved_to,
    ) -> None:
        seed(box_api, db)
        ends = clock.now + timedelta(days=3)
        collab = box_api.collaborate("f-proj", BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        box_api.end_on(collab, ends + timedelta(days=30) if moved_to == "later" else None)
        if event:
            expiry_event(box_api, event, "f-proj", collab, BOB)
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        await connector.run_sync()

        assert PROJECT <= db.readable(BOB_EMAIL)
        # Not taken even for a moment: the folder was read before anything was removed.
        assert db.removed_principals == []
        assert "0S:bob@acme.test" in db.shared_links["f-proj"]
        expected = {"f-proj": [[int((ends + timedelta(days=30)).timestamp()), "USER", BOB]]} if moved_to == "later" else {}
        assert scheduled(checkpoints) == expected
        since = len(box_api.requests)
        await connector.run_sync()
        assert item_reads(box_api, since) == []

    async def test_a_date_set_on_a_share_is_kept_until_its_read_is_made(self, box_api, db, checkpoints, clock) -> None:
        seed(box_api, db)
        collab = box_api.collaborate("f-proj", BOB)
        connector = await synced(box_api, db, checkpoints)
        ends = clock.now + timedelta(days=7)
        box_api.end_on(collab, ends)
        expiry_event(box_api, "COLLABORATION_EXPIRATION", "f-proj", collab, BOB)
        box_api.fail("GET", "/2.0/folders/f-proj", 500, times=40)

        for _ in range(6):
            await connector.run_sync()

        # Box would not answer for six runs: the read is still owed (not given up after five), and nothing was taken.
        assert pending(checkpoints)["item:f-proj"]["narrowing"] is True
        assert PROJECT <= db.readable(BOB_EMAIL)
        assert db.removed_principals == []
        box_api.faults.clear()
        await connector.run_sync()
        assert scheduled(checkpoints) == {"f-proj": [[int(ends.timestamp()), "USER", BOB]]}
        assert pending(checkpoints) == {}
        clock.now = ends + timedelta(minutes=1)
        box_api.remove_ended(clock.now)
        await connector.run_sync()
        assert db.readable(BOB_EMAIL) & PROJECT == set()

    @pytest.mark.parametrize("given_again", ["with a later date", "with no date, after it ended"])
    async def test_a_share_given_again_ends_at_its_own_date(self, box_api, db, checkpoints, clock, given_again) -> None:
        """A share removed and given again with a later date ends at the later date; one given again after the first
        ended grants again, with no date."""
        seed(box_api, db)
        first = clock.now + timedelta(days=2)
        old = box_api.collaborate("f-proj", BOB, expires_at=first)
        connector = await synced(box_api, db, checkpoints)
        if given_again == "with a later date":
            box_api.collaborations["f-proj"] = []
            collab_event(box_api, "COLLABORATION_REMOVE", "f-proj", old, BOB)
            later = first + timedelta(days=10)
            new = box_api.collaborate("f-proj", BOB, expires_at=later)
            collab_event(box_api, "COLLABORATION_INVITE", "f-proj", new, BOB)
            clock.now += timedelta(hours=1)
            await connector.run_sync()
            clock.now = first + timedelta(minutes=5)
            box_api.remove_ended(clock.now)
            await connector.run_sync()
            assert PROJECT <= db.readable(BOB_EMAIL)
            clock.now = later + timedelta(minutes=5)
            box_api.remove_ended(clock.now)

            await connector.run_sync()

            assert db.readable(BOB_EMAIL) & PROJECT == set()
            return
        clock.now = first + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        await connector.run_sync()
        assert db.readable(BOB_EMAIL) & PROJECT == set()
        again = box_api.collaborate("f-proj", BOB)
        collab_event(box_api, "COLLABORATION_INVITE", "f-proj", again, BOB)
        clock.now += timedelta(hours=1)

        await connector.run_sync()

        assert PROJECT <= db.readable(BOB_EMAIL)
        assert f"0S:{BOB_EMAIL}" in db.shared_links.get("f-proj", set())


class TestGivenAndDatedInOneSync:
    @pytest.mark.parametrize("grantee", ["user", "group"])
    @pytest.mark.parametrize("event", ["COLLABORATION_EXPIRATION", "UPDATE_COLLABORATION_EXPIRATION"])
    async def test_the_new_grantee_finds_what_nobody_could_see_before(
        self, box_api, db, checkpoints, clock, event, grantee,
    ) -> None:
        """Alice uses Box but not PipesHub, so of her folder only the file shared with Carol is stored, and the folder too
        since that file was edited. She shares the folder with Bob, or his group, and sets or moves the share's end date
        before the next sync. The two events make one mark, whose last event is the date's: Bob's root is still read
        first, and he finds everything in the folder."""
        seed(box_api, db)
        box_api.resolves_groups = box_api.reports_has_collaborations = True
        db.active_emails.discard(ALICE_EMAIL)
        box_api.collaborate("doc-in", CAROL)
        connector = await synced(box_api, db, checkpoints)
        box_api.items["doc-in"]["etag"] = "1"
        box_api.add_event("EDIT", {"item_type": "file", "item_id": "doc-in", "item_name": "in.txt",
                                   "parent": {"type": "folder", "id": "f-proj"}, "owned_by": mini(box_api, ALICE)},
                          created_by=mini(box_api, ALICE))
        await connector.run_sync()
        assert PROJECT & set(db.records) == {"f-proj", "doc-in"}
        who = "g-ops" if grantee == "group" else BOB
        dated = event == "UPDATE_COLLABORATION_EXPIRATION"
        collab = box_api.collaborate("f-proj", who, kind=grantee, expires_at=clock.now + timedelta(days=9) if dated else None)
        invited = "COLLABORATION_ACCEPT" if grantee == "group" else "COLLABORATION_INVITE"
        expiry_event(box_api, invited, "f-proj", collab, who, grantee=grantee)
        box_api.end_on(collab, clock.now + timedelta(days=30))
        expiry_event(box_api, event, "f-proj", collab, who, grantee=grantee)

        await connector.run_sync()

        assert PROJECT <= db.readable(BOB_EMAIL)


class TestBoxCannotBeRead:
    @pytest.mark.parametrize("box", ["ended the share", "has a later date for it, set with no event"])
    @pytest.mark.parametrize("item", ["doc-top", "f-proj"])
    async def test_a_read_the_graph_does_not_take_settles_nothing(
        self, box_api, db, checkpoints, clock, item, box,
    ) -> None:
        """Bob's share of an item comes to its date. Box answers the read, and the graph refuses to write that one item in
        two runs. An ended share goes all the same in the first of them, as the removal of one grant is a write of its
        own. One that the read shows with a later date stays."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=1)
        collab = box_api.collaborate(item, BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        mine = db.readable(BOB_EMAIL)
        assert item in mine
        if box != "ended the share":
            box_api.end_on(collab, ends + timedelta(days=30))
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        db.fail_write_for = {item}
        after = []
        for _ in range(3):
            await run(connector)
            after.append(db.readable(BOB_EMAIL))
            if len(after) == 2:
                assert f"item:{item}" in pending(checkpoints)
                db.fail_write_for = set()
            clock.now += timedelta(hours=1)

        assert after == [set() if box == "ended the share" else mine] * 3
        assert pending(checkpoints) == {}

    async def test_the_grant_goes_at_once_and_the_read_stays_owed_until_box_answers(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        seed(box_api, db)
        ends = clock.now + timedelta(days=3)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        box_api.fail("GET", "/2.0/folders/f-proj", 500, times=8)

        await connector.run_sync()

        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert [(item, kind) for item, kind, _ in db.removed_principals] == [("f-proj", "USER")]
        assert pending(checkpoints)["item:f-proj"]["narrowing"] is True
        assert scheduled(checkpoints) == {}
        box_api.faults.clear()
        await connector.run_sync()
        assert pending(checkpoints) == {}
        assert db.readable(BOB_EMAIL) & PROJECT == set()

    @pytest.mark.parametrize("outage", ["sign-in refused", "no user list"])
    async def test_a_run_that_cannot_read_box_at_all_still_takes_the_grant(
        self, box_api, db, checkpoints, clock, monkeypatch, outage,
    ) -> None:
        """The run stops before any item is read: Box refuses the app's sign-in, or will not give the user list."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=3)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        connector.notify = AsyncMock()
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        if outage == "sign-in refused":
            token_age(monkeypatch, 600)
            box_api.expire("tok-1")
            box_api.fail("POST", "/oauth2/token", 400, times=10_000)
        else:
            box_api.fail("GET", "/2.0/users", 503, times=10_000)
        since = len(box_api.requests)

        await run(connector)

        assert item_reads(box_api, since) == []
        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert PROJECT <= db.readable(ALICE_EMAIL)
        assert [(item, kind) for item, kind, _ in db.removed_principals] == [("f-proj", "USER")]
        # The read is owed, and the date has left the schedule: the mark carries it now.
        assert pending(checkpoints)["item:f-proj"]["narrowing"] is True
        assert scheduled(checkpoints) == {}
        box_api.faults.clear()
        await connector.run_sync()
        assert pending(checkpoints) == {}
        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert PROJECT <= db.readable(ALICE_EMAIL)

    @pytest.mark.parametrize("outage", ["item 500", "user list 503"])
    async def test_only_the_share_that_passed_goes_while_box_cannot_be_read(
        self, box_api, db, checkpoints, clock, outage,
    ) -> None:
        """Box cannot be read after Bob's date. Carol's live share, Dan's share with a later date on the same folder,
        and Bob's later share elsewhere stay; no record goes."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=1)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        box_api.collaborate("f-proj", CAROL)
        box_api.collaborate("f-proj", DAN, expires_at=ends + timedelta(days=7))
        box_api.collaborate("doc-top", BOB, expires_at=ends + timedelta(days=7))
        connector = await synced(box_api, db, checkpoints)
        connector.notify = AsyncMock()
        records_before = set(db.records)
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        if outage == "item 500":
            box_api.fail("GET", "/2.0/folders/f-proj", 500, times=50)
        else:
            box_api.fail("GET", "/2.0/users", 503, times=10_000)

        await run(connector)

        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert "doc-top" in db.readable(BOB_EMAIL)
        assert PROJECT <= db.readable(CAROL_EMAIL)
        assert PROJECT <= db.readable(DAN_EMAIL)
        assert PROJECT <= db.readable(ALICE_EMAIL)
        assert set(db.records) >= records_before
        assert [(i, k) for i, k, _ in db.removed_principals] == [("f-proj", "USER")]

    async def test_an_external_collaborators_grant_with_box_unreadable_stays_until_box_answers(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """Box cannot be read at the date: an address-only grant cannot be removed by id (UNSURE), so it stays on the
        mark until the read takes it. An address is no PipesHub user, so it gives no one access meanwhile."""
        seed(box_api, db)
        box_api.add_user("u-ext", "ext@partner.test", "Ext")
        box_api.external_users.add("u-ext")
        ends = clock.now + timedelta(days=1)
        box_api.collaborate("f-proj", "u-ext", expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        box_api.fail("GET", "/2.0/folders/f-proj", 500, times=50)
        await connector.run_sync()
        assert "ext@partner.test" in db.access("f-proj")
        assert pending(checkpoints)["item:f-proj"]["revocations"] == [["USER", "u-ext"]]
        box_api.faults.clear()

        await connector.run_sync()

        assert "ext@partner.test" not in db.access("f-proj")
        assert pending(checkpoints) == {}

    async def test_a_date_moved_where_the_connector_could_not_see_it_comes_back_with_the_read(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """Never more access than Box gives: the grant goes when its date passes unread, and the read restores it."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=3)
        collab = box_api.collaborate("f-proj", BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        box_api.end_on(collab, ends + timedelta(days=30))
        clock.now = ends + timedelta(minutes=5)
        box_api.fail("GET", "/2.0/folders/f-proj", 500, times=8)

        await connector.run_sync()
        assert db.readable(BOB_EMAIL) & PROJECT == set()

        box_api.faults.clear()
        await connector.run_sync()
        assert PROJECT <= db.readable(BOB_EMAIL)
        assert scheduled(checkpoints) == {"f-proj": [[int((ends + timedelta(days=30)).timestamp()), "USER", BOB]]}

    async def test_a_removal_the_graph_refuses_stays_on_the_mark_and_is_retried_before_anything_is_read(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        seed(box_api, db)
        ends = clock.now + timedelta(days=3)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        box_api.fail("GET", "/2.0/folders/f-proj", 500, times=8)
        db.failing.add("remove_principal_grant")

        await connector.run_sync()

        assert pending(checkpoints)["item:f-proj"]["revocations"] == [["USER", BOB]]
        assert scheduled(checkpoints) == {}
        db.failing.clear()
        box_api.fail("GET", "/2.0/folders/f-proj", 500, times=8)
        await connector.run_sync()
        assert db.readable(BOB_EMAIL) & PROJECT == set()

    async def test_the_schedule_kept_across_a_stop_hands_the_date_over_again(self, box_api, db, checkpoints, clock) -> None:
        """A stop after the marks were stored but before the dates left the schedule: the next process hands them over
        again, reads the folder now that Box answers, and takes nothing more."""
        seed(box_api, db)
        store = store_of(checkpoints)
        refuse = failing(store, "update_config", lambda key: "/box/expiries/" in key, RuntimeError("kv store unavailable"))
        refuse["on"] = False
        ends = clock.now + timedelta(days=3)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints, config_service=store)
        connector.notify = AsyncMock()
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        box_api.fail("GET", "/2.0/folders/f-proj", 500, times=8)
        refuse["on"] = True

        assert await run(connector) == FAULTED_RUN

        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert "f-proj" in scheduled(checkpoints)
        assert "item:f-proj" in pending(checkpoints)
        refuse["on"] = False
        box_api.faults.clear()
        restarted = await ready_connector(db, checkpoints, config_service=store)
        removed = len(db.removed_principals)
        await restarted.run_sync()
        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert PROJECT <= db.readable(ALICE_EMAIL)
        assert len(db.removed_principals) == removed
        assert scheduled(checkpoints) == {}
        assert pending(checkpoints) == {}

    async def test_marks_that_cannot_be_stored_leave_the_date_in_the_schedule_for_the_next_run(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """The date leaves the schedule only once the mark carrying the read is stored: here Box moved the date where
        the connector could not see it, so that read is what gives the share back."""
        seed(box_api, db)
        store = store_of(checkpoints)
        refuse = failing(store, "update_config", lambda key: key == MARKS, RuntimeError("kv store unavailable"))
        refuse["on"] = False
        ends = clock.now + timedelta(days=3)
        collab = box_api.collaborate("f-proj", BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints, config_service=store)
        later = ends + timedelta(days=30)
        box_api.end_on(collab, later)
        clock.now = ends + timedelta(minutes=5)
        box_api.fail("GET", "/2.0/folders/f-proj", 500, times=8)
        refuse["on"] = True

        await run(connector)

        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert pending(checkpoints) == {}
        assert scheduled(checkpoints) == {"f-proj": [[int(ends.timestamp()), "USER", BOB]]}
        refuse["on"] = False
        box_api.faults.clear()
        await connector.run_sync()
        assert PROJECT <= db.readable(BOB_EMAIL)
        assert scheduled(checkpoints) == {"f-proj": [[int(later.timestamp()), "USER", BOB]]}
        assert pending(checkpoints) == {}

    async def test_unlicensed_nothing_is_read_or_taken_and_the_date_stays_owed(
        self, box_api, db, checkpoints, clock, monkeypatch,
    ) -> None:
        seed(box_api, db)
        ends = clock.now + timedelta(days=3)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        async def unlicensed(_connector_id: str | None) -> bool:
            return True

        monkeypatch.setattr(db, "skips_permission_writes", unlicensed)
        since = len(box_api.requests)
        await connector.run_sync()

        assert [p for p, _ in item_reads(box_api, since) if "f-proj" in p] == []
        assert db.removed_principals == []
        assert "f-proj" in scheduled(checkpoints)


class TestRunPaths:
    async def test_a_stream_gap_after_the_date_takes_the_grant(self, box_api, db, checkpoints, clock) -> None:
        seed(box_api, db)
        ends = clock.now + timedelta(days=1)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        connector.notify = AsyncMock()
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        box_api.rejected_positions.add(str(checkpoints.cursor()["cursor"]))

        await run(connector)

        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert PROJECT <= db.readable(ALICE_EMAIL)

    async def test_a_stale_group_list_takes_the_grant_at_once(self, box_api, db, checkpoints, clock) -> None:
        """Box will not list groups after the date: no mark is applied this run, so the passed grants go at once, the
        group's from its members as the user's from Bob."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=1)
        box_api.collaborate("f-team", "g-eng", kind="group", expires_at=ends)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        connector.notify = AsyncMock()
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        box_api.fail("GET", "/2.0/groups", 503, times=10_000)

        await run(connector)

        assert db.readable(CAROL_EMAIL) & {"f-team", "doc-team"} == set()
        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert PROJECT <= db.readable(ALICE_EMAIL)
        assert sorted((i, k) for i, k, _ in db.removed_principals) == [("f-proj", "USER"), ("f-team", "GROUP")]

    async def test_a_date_that_passes_during_a_walk_ends_by_the_next_run(self, box_api, db, checkpoints, clock) -> None:
        """The full sync reads the folder before the date; the date passes (and Box removes the share) while the walk
        is still reading Alice's root."""
        seed(box_api, db)
        ends = clock.now + timedelta(minutes=30)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        fired: list[bool] = []

        def passes() -> None:
            fired.append(True)
            clock.now = ends + timedelta(minutes=1)
            box_api.remove_ended(clock.now)

        box_api.flip("/2.0/folders/f-sub/items", ALICE, passes)
        connector = await synced(box_api, db, checkpoints)
        assert fired, "the date did not pass during the walk"
        clock.now += timedelta(minutes=10)

        await connector.run_sync()

        assert db.readable(BOB_EMAIL) & PROJECT == set()

    async def test_the_end_of_run_pass_does_not_take_a_grant_that_a_read_this_run_gave_back(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """Box moved the date (no event) where the connector could not see it; the run's own read after the date finds
        the new date and keeps the grant, and the end-of-run pass takes nothing after it."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=1)
        collab = box_api.collaborate("f-proj", BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        box_api.end_on(collab, ends + timedelta(days=30))
        clock.now = ends + timedelta(minutes=5)
        removed = len(db.removed_principals)

        await connector.run_sync()

        assert PROJECT <= db.readable(BOB_EMAIL)
        assert len(db.removed_principals) == removed


class TestTheCost:
    async def test_each_ended_share_costs_one_read_of_its_item(self, box_api, db, checkpoints, clock, caplog) -> None:
        """10 of 40 dated shares have ended: the run reads those 10 files again, two calls each, and says so."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=1)
        for n in range(40):
            box_api.add_file(f"doc-{n}", f"shared-{n}.txt", ALICE)
            box_api.collaborate(f"doc-{n}", BOB, expires_at=ends + timedelta(days=n % 4 * 10))
        connector = await synced(box_api, db, checkpoints)
        assert len(scheduled(checkpoints)) == 40
        clock.now = ends + timedelta(minutes=1)
        box_api.remove_ended(clock.now)
        since = len(box_api.requests)
        caplog.set_level("INFO", logger="test.box")

        await connector.run_sync()

        reads = item_reads(box_api, since)
        ended = {f"doc-{n}" for n in range(40) if n % 4 == 0}
        # What the run says those reads cost, beside the calls Box saw.
        cost = logged_line(caplog.records, logging.INFO, "box.expiry.reads")
        assert (cost.items, cost.calls) == (len(ended), 2 * len(ended))
        assert {p.split("/")[3] for p, _ in reads if p.startswith("/2.0/files/")} == ended
        assert len([p for p, _ in reads if p.startswith("/2.0/files/")]) == 2 * len(ended)
        # Bob's root once for all of them.
        assert reads.count((f"/2.0/folders/{ROOT_ID}/items", BOB)) == 1
        assert db.readable(BOB_EMAIL) & ended == set()
        assert {f"doc-{n}" for n in range(40)} - ended <= db.readable(BOB_EMAIL)
        assert len(scheduled(checkpoints)) == 30

    @pytest.mark.timeout(300)
    async def test_many_shares_ending_at_once_cost_two_reads_each(self, box_api, db, checkpoints, clock) -> None:
        """120 files shared with 6 users all end in the same minute: the run after the date reads each file twice (its
        details and its collaborators) and each user's root once, and makes no more than 20 other calls."""
        seed(box_api, db)
        users = []
        for n in range(6):
            uid = f"u-p{n}"
            box_api.add_user(uid, f"p{n}@acme.test", f"P{n}")
            db.active_emails.add(f"p{n}@acme.test")
            users.append(uid)
        ends = clock.now + timedelta(days=1)
        files = [f"doc-m{n}" for n in range(120)]
        for n, item in enumerate(files):
            box_api.add_file(item, f"{item}.txt", ALICE)
            box_api.collaborate(item, users[n % 6], expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        since = len(box_api.requests)

        await connector.run_sync()

        calls = len(box_api.requests) - since
        reads = item_reads(box_api, since)
        assert not any(db.readable(f"p{n}@acme.test") & set(files) for n in range(6))
        assert len([p for p, _ in reads if p.startswith("/2.0/files/")]) == 2 * len(files)
        assert len([p for p, _ in reads if p == f"/2.0/folders/{ROOT_ID}/items"]) == 6
        assert calls <= 2 * len(files) + 6 + 20

    async def test_past_the_runs_cap_a_passed_date_grants_nothing_and_its_read_waits(
        self, box_api, db, checkpoints, clock, monkeypatch,
    ) -> None:
        """At most ``EXPIRY_READS_PER_RUN`` items are read again a run for their end dates, soonest first: the rest keep
        no grant meanwhile (removed, graph only), keep their dates, and are read by the runs after."""
        monkeypatch.setattr(expiry, "EXPIRY_READS_PER_RUN", 4)
        seed(box_api, db)
        ends = clock.now + timedelta(days=1)
        files = [f"doc-c{n}" for n in range(10)]
        for n, item in enumerate(files):
            box_api.add_file(item, f"{item}.txt", ALICE)
            box_api.collaborate(item, BOB, expires_at=ends + timedelta(seconds=n))
        connector = await synced(box_api, db, checkpoints)
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        read_each_run = []
        for _ in range(3):
            since = len(box_api.requests)
            await connector.run_sync()
            read_each_run.append(sorted({p.split("/")[3] for p, _ in item_reads(box_api, since) if p.startswith("/2.0/files/")}))
            assert db.readable(BOB_EMAIL) & set(files) == set()

        assert read_each_run == [files[:4], files[4:8], files[8:]]
        assert scheduled(checkpoints) == {}
        assert pending(checkpoints) == {}
        assert PROJECT - db.readable(ALICE_EMAIL) == set()

    @pytest.mark.parametrize("away", ["inactive in Box", "not a managed user yet"])
    async def test_past_the_runs_cap_a_grantee_linked_since_reads_nothing_of_a_share_that_ended(
        self, box_api, db, checkpoints, clock, monkeypatch, away,
    ) -> None:
        """Bob's shares of five files end on one day, and a run reads two files again. He has no linked account when they are
        read, nor in the first run after that day (inactive in Box, or not a managed user yet), so he holds the grants
        by his address, and those on the three files that wait cannot be found to remove. The next run links him: he
        reads none of the five, the one still waiting too."""
        monkeypatch.setattr(expiry, "EXPIRY_READS_PER_RUN", 2)
        seed(box_api, db)
        if away == "inactive in Box":
            box_api.set_status(BOB, "inactive")
        else:
            box_api.external_users.add(BOB)
        ends = clock.now + timedelta(days=1)
        files = [f"doc-c{n}" for n in range(5)]
        for n, item in enumerate(files):
            box_api.add_file(item, f"{item}.txt", ALICE)
            box_api.collaborate(item, BOB, expires_at=ends + timedelta(seconds=n))
        connector = await synced(box_api, db, checkpoints)
        assert all(BOB_EMAIL in db.access(item) for item in files)
        assert BOB_EMAIL not in db.app_users
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        await connector.run_sync()
        assert [item for item in files if BOB_EMAIL in db.access(item)] == files[2:]
        box_api.external_users.discard(BOB)
        box_api.set_status(BOB, "active")
        clock.now += timedelta(hours=1)

        await connector.run_sync()

        assert BOB_EMAIL in db.app_users
        assert sorted(scheduled(checkpoints)) == files[4:]
        assert db.readable(BOB_EMAIL) & set(files) == set()
