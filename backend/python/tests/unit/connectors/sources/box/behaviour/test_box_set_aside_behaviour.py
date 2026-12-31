"""What a platform full run's re-read sets aside, on the walk-once connector.

A returning owner's record that Box moved, with no event, under a folder the re-read cannot vouch for, is set aside in a
platform full run (``_keep_stored_place``): the unlink takes it, unless the run ends without one, when it is written at
its stored place with its own full Box list (``_write_unplaced``). The world: zed's fold-team (bob
reads it; bob inactive in PipesHub) holds file-plan (or fold-sub with file-in), shared with alice, with carol and with
group g-1 (erin). While zed is away (content kept available) Box moves it into fold-up/fold-dest and removes alice's share;
zed comes back, and its read of fold-dest keeps failing. dan's failing listing makes a full sync incomplete.
"""

from __future__ import annotations

import logging
from contextlib import nullcontext

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    ready_connector,
)
from box_walk_worlds import runner_graph
from test_box_account_worlds import replacing_writes
from test_box_departed_accounts_behaviour import (
    ALICE,
    BOB,
    CAROL,
    DAN,
    EMAIL,
    add,
    box_reads_with_links,
    mail,
    platform_full_sync_unlinking,
    run_kind,
)

from app.config.constants.arangodb import AppStatus
from app.connectors.core.base.connector.failure_notices import ReconnectRequiredError
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.sync_runner import run_sync_task
from app.connectors.sources.box.connector import BoxSyncIncompleteError

ZED, ERIN = "u-zed", "u-erin"


@pytest.fixture(autouse=True)
def _replacing(db, monkeypatch) -> None:
    replacing_writes(db, monkeypatch)
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())


def over(api: FakeBoxApi, db: FakeBoxRecordsDb, uid: str) -> set[str]:
    return db.readable(mail(uid)) - box_reads_with_links(api, uid)


def under(api: FakeBoxApi, db: FakeBoxRecordsDb, uid: str) -> set[str]:
    return box_reads_with_links(api, uid) - db.readable(mail(uid))


def reads(db: FakeBoxRecordsDb, inside: list[str]) -> dict[str, list[str]]:
    return {u: sorted(set(inside) & db.readable(mail(u))) for u in (ALICE, BOB, CAROL, ERIN)}


async def world(api: FakeBoxApi, db: FakeBoxRecordsDb, *, item: str, carol: str, group: str) -> tuple[str, list[str]]:
    for uid in (ALICE, BOB, ZED, ERIN):
        add(api, db, uid)
    add(api, db, CAROL, pipeshub=carol == "walked")
    api.add_group("g-1", "Team", (ERIN,))
    api.add_folder("fold-team", "Team", ZED)
    api.collaborate("fold-team", BOB)
    api.add_folder("fold-up", "Up", ZED)
    api.add_folder("fold-dest", "Dest", ZED, parent="fold-up")
    if item == "file":
        api.add_file("file-plan", "plan.txt", ZED, parent="fold-team")
        top, inside = "file-plan", ["file-plan"]
    else:
        api.add_folder("fold-sub", "Sub", ZED, parent="fold-team")
        api.add_file("file-in", "in.txt", ZED, parent="fold-sub")
        top, inside = "fold-sub", ["file-in", "fold-sub"]
    api.collaborate(top, ALICE)
    if carol != "none":
        api.collaborate(top, CAROL)
    if group != "none":
        api.collaborate(top, "g-1", kind="group")
    return top, inside


async def away_and_move(api: FakeBoxApi, db: FakeBoxRecordsDb, connector, top: str) -> None:
    db.active_emails.discard(EMAIL[BOB])
    db.active_emails.discard(mail(ERIN))
    db.active_emails.discard(mail(ZED))
    api.set_status(ZED, "inactive", keep_available=True)
    await connector.run_sync()
    api.items[top]["parent"] = "fold-dest"
    api.collaborations[top] = [c for c in api.collaborations[top] if c["accessible_by"]["id"] != ALICE]
    api.set_status(ZED, "active")
    api.fail("GET", "/2.0/folders/fold-dest", 503, times=100_000, as_user=ZED)


def make_incomplete(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    add(api, db, DAN)
    api.add_folder("fold-dan", "Dan's", DAN)
    api.fail("GET", "/2.0/folders/fold-dan/items", 503, times=100_000, as_user=DAN)


class TestTheSetAsideWrite:
    @pytest.mark.parametrize("item", ["file", "folder"])
    async def test_a_failed_set_aside_write_leaves_the_run_incomplete_and_the_next_run_takes_the_share_off(
        self, box_api, db, checkpoints, item,
    ) -> None:
        """Set-aside write fails. The store raises on the set-aside write only. The run does
        not fail: the write is logged, the run ends incomplete and nothing is unlinked; alice keeps her stored share for
        that run (declared). The next run, the fault still on, takes it off."""
        top, inside = await world(box_api, db, item=item, carol="outside", group="kept")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        await away_and_move(box_api, db, connector, top)
        make_incomplete(box_api, db)
        db.fail_write_for.add(top)
        original = connector._write_unplaced

        async def write_unplaced() -> None:
            try:
                await original()
            finally:
                db.fail_write_for.discard(top)

        connector._write_unplaced = write_unplaced

        _, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is False and unlinked == []
        await run_kind("incremental", connector, checkpoints, db)
        assert reads(db, inside)[ALICE] == []
        assert over(box_api, db, ALICE) == set()

    @pytest.mark.parametrize("item", ["file", "folder"])
    async def test_a_run_made_incomplete_only_after_the_reread_still_writes_what_was_set_aside(
        self, box_api, db, checkpoints, item,
    ) -> None:
        """Nothing is cut short until after the re-read: the share-history replay fails. The run
        is incomplete, so what was set aside is written at its stored place with its own list: alice loses it, carol
        keeps it. (No group share: one would have it written at the top anyway, and hide a write made too
        early.)"""
        top, inside = await world(box_api, db, item=item, carol="outside", group="none")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        await away_and_move(box_api, db, connector, top)
        box_api.fail("GET", "/2.0/events", 503, times=100, query={"stream_type": "admin_logs"})

        _, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is False and unlinked == []
        got = reads(db, inside)
        assert got[ALICE] == [] and got[CAROL] == sorted(inside), got
        assert db.records[top].parent_external_record_id == "fold-team"

    async def test_a_leftover_from_a_raised_run_is_never_written(self, box_api, db, checkpoints) -> None:
        """A platform run raises after the re-read set file-plan aside. Box then gives alice her
        share back and removes carol's, and the fault ends. A connector full sync that ends incomplete writes the
        record as Box has it now, never the old set-aside state."""
        top, inside = await world(box_api, db, item="file", carol="outside", group="none")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        await away_and_move(box_api, db, connector, top)
        make_incomplete(box_api, db)
        original = connector._replay_share_history

        async def boom(*_a, **_kw) -> None:
            connector._replay_share_history = original
            raise RuntimeError("after the re-read")

        connector._replay_share_history = boom
        with pytest.raises(RuntimeError, match="after the re-read"):
            await platform_full_sync_unlinking(connector, checkpoints, db)
        box_api.collaborate(top, ALICE)
        box_api.collaborations[top] = [c for c in box_api.collaborations[top] if c["accessible_by"]["id"] != CAROL]
        box_api.faults[:] = [f for f in box_api.faults if f.as_user != ZED]
        checkpoints.sync_points.clear()

        await connector.run_sync()

        assert connector.full_sync_coverage().complete is False
        assert set(inside) <= db.readable(EMAIL[ALICE])
        assert not set(inside) & db.readable(EMAIL[CAROL])

    @pytest.mark.parametrize("item", ["file", "folder"])
    async def test_a_run_that_raises_after_the_reread_hands_what_it_set_aside_to_the_end_step(
        self, box_api, db, checkpoints, item,
    ) -> None:
        """The run raises after the re-read set the record aside (the share-history replay raises),
        so ``_write_unplaced`` is never reached. The end-of-run step writes the record at its stored place with its own
        list: alice, whose share Box removed, reads nothing after the failed run; carol (outside) keeps it."""
        top, inside = await world(box_api, db, item=item, carol="outside", group="none")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        await away_and_move(box_api, db, connector, top)

        async def boom(*_a, **_kw) -> None:
            raise RuntimeError("replay failed")

        connector._replay_share_history = boom
        with pytest.raises(RuntimeError, match="replay failed"):
            await platform_full_sync_unlinking(connector, checkpoints, db)

        assert db.records[top].parent_external_record_id == "fold-team"
        assert reads(db, inside)[ALICE] == [] and over(box_api, db, ALICE) == set()
        assert reads(db, inside)[CAROL] == sorted(inside)

    async def test_a_record_set_aside_in_a_platform_full_sync_whose_preparation_failed_is_written(
        self, box_api, db, checkpoints,
    ) -> None:
        """After a complete platform full sync, zed returns and the next run is a platform full sync
        whose preparation failed: it runs incrementally, the platform unlinks nothing after it, and its coverage must
        read incomplete. The restore's re-read sets file-plan aside, and the end-of-run step writes it at its stored
        place with its own list: alice, whose share Box removed, reads nothing; carol (outside) keeps it."""
        top, inside = await world(box_api, db, item="file", carol="outside", group="none")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        await platform_full_sync_unlinking(connector, checkpoints, db)
        await away_and_move(box_api, db, connector, top)

        await run_sync_task(
            connector, CONNECTOR_ID, runner_graph(db), logging.getLogger("test.box.runner"),
            start_status=AppStatus.FULL_SYNCING.value, sync_points_reset=False,
        )

        got = reads(db, inside)
        assert got[ALICE] == [] and got[CAROL] == sorted(inside), got
        assert over(box_api, db, ALICE) == set()


class TestWhatAWalkSees:
    @pytest.mark.parametrize("end", ["complete", "incomplete"])
    async def test_a_walk_through_the_destination_folder_does_not_keep_the_old_place_readable(
        self, box_api, db, checkpoints, end,
    ) -> None:
        """carol (walked) collaborates on fold-dest, not on file-plan, so her walk
        lists file-plan in fold-dest. It writes it there, and as fold-dest cannot be vouched for, at the top: bob does
        not read it through fold-team during the fault, carol does. After the fault nothing is extra or missing."""
        top, inside = await world(box_api, db, item="file", carol="walked", group="kept")
        box_api.collaborations[top] = [c for c in box_api.collaborations[top] if c["accessible_by"]["id"] != CAROL]
        box_api.collaborate("fold-dest", CAROL)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        await away_and_move(box_api, db, connector, top)
        if end == "incomplete":
            make_incomplete(box_api, db)

        await platform_full_sync_unlinking(connector, checkpoints, db)

        got = reads(db, inside)
        assert got[ALICE] == [] and got[BOB] == [] and got[CAROL] == inside, got
        assert db.records[top].parent_external_record_id != "fold-team"
        box_api.faults.clear()
        await connector.run_sync()
        await platform_full_sync_unlinking(connector, checkpoints, db)
        for uid in (ALICE, BOB, CAROL, ERIN):
            assert over(box_api, db, uid) == set(), (uid, sorted(db.readable(mail(uid))))
        assert under(box_api, db, CAROL) == set()


class TestOpenedBeyondUsers:
    async def test_a_set_aside_record_opened_to_a_group_comes_back(self, box_api, db, checkpoints) -> None:
        """file-plan's own list names only g-1 (erin, a PipesHub user here). A complete platform run would leave it to
        the unlink, and no walk lists such a record, so it would never come back. It is written at the top with only its
        own grants, so nobody reads more than Box allows: erin reads it, alice and bob do not. After the fault the sweep
        puts it back in fold-dest."""
        top, inside = await world(box_api, db, item="file", carol="none", group="kept")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        await away_and_move(box_api, db, connector, top)
        db.active_emails.add(mail(ERIN))

        _, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete and top not in unlinked
        assert db.records[top].parent_external_record_id is None
        got = reads(db, inside)
        assert got[ALICE] == [] and got[BOB] == [] and got[ERIN] == inside, got
        for uid in (ALICE, BOB, CAROL, ERIN):
            assert over(box_api, db, uid) == set(), (uid, got)
        box_api.faults.clear()
        await connector.run_sync()
        await platform_full_sync_unlinking(connector, checkpoints, db)
        assert db.records[top].parent_external_record_id == "fold-dest"
        for uid in (ALICE, BOB, CAROL, ERIN):
            assert over(box_api, db, uid) == set(), (uid, sorted(db.readable(mail(uid))))
            if mail(uid) in db.active_emails:
                assert under(box_api, db, uid) & set(inside) == set(), uid

    async def test_a_set_aside_record_with_only_a_company_link_is_unlinked_and_read_by_no_one(self, box_api, db, checkpoints) -> None:
        """file-plan's own list names no one: its only share is a company link, which grants nothing. No walk lists the
        record and nothing grants it, so a complete platform run leaves it to the unlink, and nobody reads it."""
        top, inside = await world(box_api, db, item="file", carol="none", group="none")
        box_api.items[top]["shared_link_access"] = "company"
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        await away_and_move(box_api, db, connector, top)
        db.active_emails.add(mail(ERIN))

        _, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete and top in unlinked
        got = reads(db, inside)
        assert all(v == [] for v in got.values()), got
        for uid in (ALICE, BOB, CAROL, ERIN):
            assert over(box_api, db, uid) == set(), (uid, got)


class TestARefusedSignInLeavesNoUnlink:
    async def test_a_move_left_to_the_unlink_is_written_when_box_then_refuses_the_app(self, box_api, db, checkpoints) -> None:
        """Zed, who is not in PipesHub, comes back, and the re-read of his records leaves file-plan, which Box moved out of
        Team, to the platform's unlink: nobody in PipesHub reads it. Box then refuses the app at his next record. The
        run fails and covers nothing, so nothing is unlinked: file-plan is written where Box has it, or bob would go on
        reading it through Team."""
        add(box_api, db, BOB)
        add(box_api, db, ZED, pipeshub=False)
        box_api.add_folder("fold-team", "Team", ZED)
        box_api.collaborate("fold-team", BOB)
        box_api.add_folder("fold-dest", "Dest", ZED)
        box_api.add_file("file-plan", "plan.txt", ZED, parent="fold-team")
        box_api.add_file("file-zz", "zz.txt", ZED, parent="fold-team")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.set_status(ZED, "inactive", keep_available=True)
        await connector.run_sync()
        box_api.items["file-plan"]["parent"] = "fold-dest"
        # Bob's walk does not show file-zz either, so the re-read asks zed about both.
        box_api.items["file-zz"]["parent"] = "fold-dest"
        box_api.set_status(ZED, "active")
        assert "file-plan" in db.readable(mail(BOB))
        box_api.refuse_app_from("GET", "/2.0/files/file-zz", ZED)

        with pytest.raises(ReconnectRequiredError):
            await platform_full_sync_unlinking(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is False
        assert db.records["file-plan"].parent_external_record_id != "fold-team"
        assert "file-plan" not in db.readable(mail(BOB))


class TestAStoreFaultAtTheEndLeavesNoUnlink:
    """PipesHub's own store fails at the last read of a full sync, that of the changes still to apply. The coverage ends
    incomplete, so the platform unlinks nothing, and what the run had left to that unlink is written instead."""

    @staticmethod
    def _fail_the_last_read(connector, *, first: bool = True) -> None:
        """``first``: the first of the reads at the end; otherwise only a second one."""
        original, reads_so_far = connector._tell_what_waits_for_a_full_sync, []

        async def last_read() -> None:
            reads_so_far.append(1)
            connector.config_service.fail_kv = first or len(reads_so_far) > 1
            try:
                await original()
            finally:
                connector.config_service.fail_kv = False

        connector._tell_what_waits_for_a_full_sync = last_read

    @pytest.mark.parametrize("fault", ["none", "first read", "second read", "events refused"])
    async def test_a_move_left_to_the_unlink_is_written(self, box_api, db, checkpoints, fault) -> None:
        """Zed, who is not in PipesHub, comes back, and the re-read of his records leaves file-plan, which Box moved out of
        Team, to the unlink: nobody in PipesHub reads it. With no unlink it is written where Box has it, or bob would go
        on reading it through Team. The end is decided on one read: a second that fails changes nothing. Nor does a refused
        event stream: that run ends failed, but all of Box was read, so its unlink runs."""
        add(box_api, db, BOB)
        add(box_api, db, ZED, pipeshub=False)
        box_api.add_folder("fold-team", "Team", ZED)
        box_api.collaborate("fold-team", BOB)
        box_api.add_folder("fold-dest", "Dest", ZED)
        box_api.add_file("file-plan", "plan.txt", ZED, parent="fold-team")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        box_api.set_status(ZED, "inactive", keep_available=True)
        await connector.run_sync()
        box_api.items["file-plan"]["parent"] = "fold-dest"
        box_api.set_status(ZED, "active")
        assert "file-plan" in db.readable(mail(BOB))
        if fault == "events refused":
            box_api.fail("GET", "/2.0/events", 403, times=1000, code="access_denied_insufficient_permissions")
        elif fault != "none":
            self._fail_the_last_read(connector, first=fault == "first read")

        with pytest.raises(BoxSyncIncompleteError) if fault == "events refused" else nullcontext():
            await platform_full_sync_unlinking(connector, checkpoints, db)

        assert ("file-plan" in db.records) is (fault == "first read")
        assert connector.full_sync_coverage().complete is (fault != "first read")
        assert "file-plan" not in db.readable(mail(BOB))

    @pytest.mark.parametrize("carol", ["none", "outside"])
    @pytest.mark.parametrize("item", ["file", "folder"])
    async def test_what_was_set_aside_is_written(self, box_api, db, checkpoints, item, carol) -> None:
        """The re-read cannot vouch for the folder Box moved the item to, and leaves it to the unlink. With no unlink it is
        written at its stored place with its own list: alice, whose share Box removed, reads nothing. Only an item whose
        list still names somebody (carol) waits for that step; the grants of the other go with the re-read itself."""
        top, inside = await world(box_api, db, item=item, carol=carol, group="none")
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        await away_and_move(box_api, db, connector, top)
        db.active_emails.add(mail(ERIN))
        assert reads(db, inside)[ALICE] == sorted(inside)
        self._fail_the_last_read(connector)

        _, unlinked = await platform_full_sync_unlinking(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete is False and unlinked == []
        assert db.records[top].parent_external_record_id == "fold-team"
        assert reads(db, inside)[ALICE] == [] and over(box_api, db, ALICE) == set()
