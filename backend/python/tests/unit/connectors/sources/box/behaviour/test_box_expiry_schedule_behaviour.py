"""The end dates a Box connector keeps (``expiry.py``), against a fake Box API with the real SDK: how Box's dates are read,
what a full key keeps, and what a run does when the key-value store cannot read or write the schedule.

Each test runs a full sync before the date, then moves the connector's clock (``expiry.utc_now``) past it and has the
fake do what Box does there (``remove_ended``), unless the test is about Box being behind. A schedule key that "cannot
be decoded" raises on every read, as Redis and etcd raise ``ConnectionError`` for a value they cannot parse
(``app/config/AGENTS.md``); compare-and-set reads first, so its writes fail too. "A new connector each run" is how an
external sync executor builds them: nothing a run holds in memory is there for the next one.
"""

from __future__ import annotations

import copy
import logging
from datetime import timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock

import pytest
from box_behaviour_fakes import ROOT_ID, ready_connector, token_age
from box_expiry_worlds import (
    ALICE,
    ALICE_EMAIL,
    BOB,
    BOB_EMAIL,
    CAROL,
    CAROL_EMAIL,
    DAN,
    DAN_EMAIL,
    EXPIRIES,
    FAULTED_RUN,
    MARKS,
    PROJECT,
    Clock,
    collab_event,
    expiry_event,
    failing,
    fault_notices,
    files_from_outside,
    ids_in_one_shard,
    item_reads,
    key_of,
    mini,
    position,
    run,
    seed,
    store_of,
    synced,
    two_ids_in_different_shards,
)
from box_expiry_worlds import pending as pending_in
from box_expiry_worlds import scheduled as scheduled_in
from box_walk_worlds import platform_full_sync_ends as platform_full_sync

from app.connectors.sources.box import expiry
from app.connectors.sources.box.events import MAX_MARK_ATTEMPTS
from tests.support.log_capture import logged_line


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(expiry, "utc_now", clock.utc_now)
    return clock


def scheduled(checkpoints) -> dict:
    return scheduled_in(checkpoints.kv)


def pending(checkpoints) -> dict:
    return pending_in(checkpoints.kv)


def move_out(api: Any, item_id: str) -> None:  # noqa: ANN401
    """Alice moves a file of hers to her own root; Box logs MOVE."""
    api.items[item_id]["parent"] = ROOT_ID
    api.add_event("MOVE", {"item_type": "file", "item_id": item_id, "item_name": api.items[item_id]["name"],
                           "owned_by": {"type": "user", "id": ALICE}}, created_by=mini(api, ALICE))


class TestTheDates:
    @pytest.mark.parametrize("raw", ["{local}-08:00", "{utc}Z", "{utc}.250+00:00", "{local}.5-08:00"],
                             ids=["offset", "zulu", "fraction-utc", "fraction-offset"])
    async def test_box_date_formats_end_at_the_right_instant(self, box_api, db, checkpoints, clock, raw) -> None:
        """Box answers ``expires_at`` as ISO 8601 with an offset (``2012-12-12T10:53:43-08:00``). The same instant
        written four ways ends the share at that instant: kept a minute before, gone a minute after. A fraction of a
        second rounds the check up, so the read then finds the date passed."""
        seed(box_api, db)
        ends = clock.now + timedelta(hours=10)
        local = ends.astimezone(timezone(timedelta(hours=-8))).replace(tzinfo=None).isoformat(timespec="seconds")
        utc = ends.astimezone(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
        collab = box_api.collaborate("f-proj", BOB)
        box_api.collaborations["f-proj"][0]["expires_at"] = raw.format(local=local, utc=utc)
        connector = await synced(box_api, db, checkpoints)
        fraction = 1 if "." in raw else 0
        assert scheduled(checkpoints) == {"f-proj": [[int(ends.timestamp()) + fraction, "USER", BOB]]}
        clock.now = ends - timedelta(minutes=1)
        await connector.run_sync()
        assert PROJECT <= db.readable(BOB_EMAIL)
        clock.now = ends + timedelta(minutes=1)
        box_api.collaborations["f-proj"] = [c for c in box_api.collaborations["f-proj"] if c["id"] != collab]

        await connector.run_sync()

        assert db.readable(BOB_EMAIL) & PROJECT == set()

    async def test_a_run_at_the_exact_second_of_the_date_ends_it_and_one_a_second_before_keeps_it(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        seed(box_api, db)
        ends = clock.now + timedelta(days=1)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        clock.now = ends - timedelta(seconds=1)
        since = len(box_api.requests)
        await connector.run_sync()
        assert PROJECT <= db.readable(BOB_EMAIL)
        assert item_reads(box_api, since) == []
        clock.now = ends

        await connector.run_sync()

        assert db.readable(BOB_EMAIL) & PROJECT == set()

    async def test_a_date_that_is_not_a_date_grants_nothing_and_leaves_the_rest_alone(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        seed(box_api, db)
        box_api.collaborate("f-proj", BOB)
        box_api.collaborations["f-proj"][0]["expires_at"] = "tomorrow-ish"
        box_api.collaborate("f-proj", CAROL)

        await synced(box_api, db, checkpoints)

        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert PROJECT <= db.readable(CAROL_EMAIL)
        assert scheduled(checkpoints) == {}

    @pytest.mark.parametrize("host", ["behind Box", "ahead of Box"])
    async def test_clock_skew_only_moves_the_end_by_the_skew(self, box_api, db, checkpoints, clock, host) -> None:
        """Behind: Box removed the share at its date while the host thinks it is 10 minutes earlier; the run still
        grants it (by the skew), and the first run after the host passes the date ends it. Ahead: the host passes the
        date while Box still lists the share; access goes early, and stays gone once Box removes it."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=1)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        if host == "behind Box":
            box_api.remove_ended(ends + timedelta(minutes=1))
            clock.now = ends - timedelta(minutes=10)
            await connector.run_sync()
            assert PROJECT <= db.readable(BOB_EMAIL)
            clock.now = ends + timedelta(seconds=30)
        else:
            clock.now = ends + timedelta(minutes=10)
            await connector.run_sync()
            assert db.readable(BOB_EMAIL) & PROJECT == set()
            box_api.remove_ended(ends)

        await connector.run_sync()

        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert scheduled(checkpoints) == {}

    async def test_two_dates_on_one_item_end_one_at_a_time(self, box_api, db, checkpoints, clock) -> None:
        seed(box_api, db)
        first = clock.now + timedelta(days=1)
        second = first + timedelta(days=1)
        box_api.collaborate("f-proj", BOB, expires_at=first)
        box_api.collaborate("f-proj", CAROL, expires_at=second)
        connector = await synced(box_api, db, checkpoints)
        clock.now = first + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        await connector.run_sync()
        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert PROJECT <= db.readable(CAROL_EMAIL)
        assert scheduled(checkpoints) == {"f-proj": [[int(second.timestamp()), "USER", CAROL]]}
        clock.now = second + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        await connector.run_sync()

        assert db.readable(CAROL_EMAIL) & PROJECT == set()
        assert scheduled(checkpoints) == {}


class TestTheSchedule:
    async def test_a_full_key_keeps_the_soonest_and_takes_the_latest_grants_now(
        self, box_api, db, checkpoints, clock, monkeypatch, caplog,
    ) -> None:
        """The cap set to 2: four files in one key, shares ending on four days. The two that end soonest are kept and
        end on their dates; the two latest keep no grant at once, and that is logged."""
        monkeypatch.setattr(expiry, "SHARD_CAP", 2)
        seed(box_api, db)
        files = ids_in_one_shard("doc", 4)
        base = clock.now + timedelta(days=1)
        for n, item in enumerate(files):
            box_api.add_file(item, f"{item}.txt", ALICE)
            box_api.collaborate(item, BOB, expires_at=base + timedelta(days=n))
        with caplog.at_level(logging.WARNING, logger="test.box"):
            connector = await synced(box_api, db, checkpoints)
        logged_line(caplog.records, logging.WARNING, "box.expiry.schedule_full")
        assert db.readable(BOB_EMAIL) & set(files) == set(files[:2])
        assert sorted(scheduled(checkpoints)) == sorted(files[:2])
        clock.now = base + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        await connector.run_sync()

        assert db.readable(BOB_EMAIL) & set(files) == {files[1]}

    @pytest.mark.xfail(strict=True, reason=(
        "Known limit: a share a full key has no room for keeps no date, and its grant is removed by the grantee's id. "
        "An external collaborator known by address only has no id to remove (UNSURE), and nothing schedules a read "
        "of the item, so the address keeps its grant until something reads the item again. It gives no one access, "
        "unless that person's Box account is linked before then."))
    async def test_a_crowded_external_share_keeps_its_grant_until_read(
        self, box_api, db, checkpoints, clock, monkeypatch,
    ) -> None:
        monkeypatch.setattr(expiry, "SHARD_CAP", 1)
        seed(box_api, db)
        box_api.add_user("u-ext", "ext@partner.test", "Ext")
        box_api.external_users.add("u-ext")
        files = ids_in_one_shard("doc", 2)
        base = clock.now + timedelta(days=1)
        for n, item in enumerate(files):
            box_api.add_file(item, f"{item}.txt", ALICE)
            box_api.collaborate(item, "u-ext", expires_at=base + timedelta(days=n))
        connector = await synced(box_api, db, checkpoints)
        assert sorted(scheduled(checkpoints)) == [files[0]]
        clock.now = base + timedelta(days=1, minutes=5)
        box_api.remove_ended(clock.now)

        await connector.run_sync()

        assert "ext@partner.test" not in db.access(files[0])
        assert "ext@partner.test" not in db.access(files[1])

    @pytest.mark.parametrize("other_key", ["takes writes", "refuses writes"])
    async def test_a_full_key_leaves_no_grant_without_a_date_at_a_root_read_in_an_ordinary_sync(
        self, box_api, db, checkpoints, clock, monkeypatch, other_key,
    ) -> None:
        """One date a key. Bob and Carol join PipesHub, and a folder is stored from Bob's root in one write, with three files
        dated for Carol: the dates of two go into one key, and that of the third into another key. There the dates are kept
        before the files are written, so Carol's grant with no room for its date goes after that write, not before it, and
        before the run goes on, as a stop would leave it. While the other key refuses writes too, whose read is stored with a
        mark in between."""
        monkeypatch.setattr(expiry, "SHARD_CAP", 1)
        seed(box_api, db)
        kept, crowded = ids_in_one_shard("ext", 2)
        other = next(f"ext-o{n}" for n in range(200) if expiry.shard_of(f"ext-o{n}") != expiry.shard_of(kept))
        files_from_outside(box_api, kept, crowded, other, folder="f-ext")
        box_api.collaborate("f-ext", BOB)
        for days, item in enumerate((kept, crowded, other), start=1):
            box_api.collaborate(item, CAROL, expires_at=clock.now + timedelta(days=days))
        db.active_emails -= {BOB_EMAIL, CAROL_EMAIL}
        store = store_of(checkpoints)
        connector = await synced(box_api, db, checkpoints, config_service=store)
        connector.notify = AsyncMock()
        db.active_emails |= {BOB_EMAIL, CAROL_EMAIL}
        if other_key == "refuses writes":
            failing(store, "update_config", lambda key: key == key_of(other), RuntimeError("kv store refuses this key"))
        next_steps = []
        link = db.link_shared_records

        async def link_shared_records(*args: Any, **kwargs: Any) -> int:  # noqa: ANN401
            next_steps.append(db.readable(CAROL_EMAIL))
            return await link(*args, **kwargs)

        db.link_shared_records = link_shared_records

        await run(connector)

        assert next_steps[0] == {kept, other}
        assert db.readable(CAROL_EMAIL) == {kept, other}
        assert db.readable(BOB_EMAIL) == {"f-ext", kept, crowded, other}
        assert (other in scheduled(checkpoints)) is (other_key == "takes writes")

    @pytest.mark.parametrize("groups", ["read", "not read"])
    async def test_a_full_walk_writes_each_key_once(self, box_api, db, checkpoints, clock, groups) -> None:
        """Three dated files in one key, each written on its own. A full walk is made again until its dates are kept, so it
        keeps them at its checkpoints and its end alone, also in a run that could not read the groups and so keeps no
        checkpoint."""
        seed(box_api, db)
        files = ids_in_one_shard("doc", 3)
        for item in files:
            box_api.add_file(item, f"{item}.txt", ALICE)
            box_api.collaborate(item, BOB, expires_at=clock.now + timedelta(days=3))
        if groups == "not read":
            box_api.fail("GET", "/2.0/groups", 503, times=100)
        store = store_of(checkpoints)
        written = []
        real = store.update_config

        async def update_config(key: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if key.startswith(EXPIRIES):
                written.append(key)
            return await real(key, *args, **kwargs)

        store.update_config = update_config  # type: ignore[method-assign]
        connector = await ready_connector(db, checkpoints, config_service=store)
        connector.notify = AsyncMock()

        await run(connector)

        assert sorted(scheduled(checkpoints)) == sorted(files)
        assert written == [key_of(files[0])]

    async def test_a_date_read_when_its_owner_came_back_outlives_the_process(self, box_api, db, checkpoints, clock) -> None:
        """Alice uses Box but not PipesHub. She is switched off, which hides Project from Bob, and his share's date is moved
        nearer meanwhile, with no event anyone can read. Once she is back, what she owns is read again in a sync that has no
        other change to apply: a restarted process still ends the share at its new date."""
        seed(box_api, db)
        db.active_emails.discard(ALICE_EMAIL)
        shared = box_api.collaborate("f-proj", BOB, expires_at=clock.now + timedelta(days=30))
        connector = await synced(box_api, db, checkpoints)
        assert PROJECT <= db.readable(BOB_EMAIL)
        box_api.set_status(ALICE, "inactive")
        await run(connector)
        assert db.readable(BOB_EMAIL) & PROJECT == set()
        ends = clock.now + timedelta(days=2)
        box_api.end_on(shared, ends)
        box_api.set_status(ALICE, "active")
        clock.now += timedelta(hours=1)
        await run(connector)
        assert PROJECT <= db.readable(BOB_EMAIL)
        restarted = await ready_connector(db, checkpoints, config_service=store_of(checkpoints))
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        await run(restarted)

        assert db.readable(BOB_EMAIL) & PROJECT == set()

    async def test_a_crowded_share_the_graph_will_not_remove_holds_the_stream_until_it_is_removed(
        self, box_api, db, checkpoints, clock, monkeypatch,
    ) -> None:
        """Alice sets dates on two of Bob's shares in one full key (cap 1): the later one has no room, so its grant must
        go, and the graph refuses. The stream stays before the events, so a restarted process reads them again and
        removes the grant once the graph takes it; the share with room keeps its grant until its date."""
        monkeypatch.setattr(expiry, "SHARD_CAP", 1)
        seed(box_api, db)
        files = ids_in_one_shard("doc", 2)
        collabs = []
        for item in files:
            box_api.add_file(item, f"{item}.txt", ALICE)
            collabs.append(box_api.collaborate(item, BOB))
        store = store_of(checkpoints)
        connector = await synced(box_api, db, checkpoints, config_service=store)
        start = position(checkpoints)
        base = clock.now + timedelta(days=1)
        for n, (item, collab) in enumerate(zip(files, collabs, strict=True)):
            box_api.end_on(collab, base + timedelta(days=n))
            expiry_event(box_api, "COLLABORATION_EXPIRATION", item, collab, BOB)
        db.failing.add("remove_principal_grant")
        clock.now += timedelta(hours=1)

        await run(connector)

        assert set(files) <= db.readable(BOB_EMAIL)
        assert position(checkpoints) == start
        db.failing.clear()
        restarted = await ready_connector(db, checkpoints, config_service=store)
        clock.now += timedelta(hours=1)
        await restarted.run_sync()
        assert db.readable(BOB_EMAIL) & set(files) == {files[0]}
        assert sorted(scheduled(checkpoints)) == [files[0]]
        assert position(checkpoints) == box_api.stream_head
        clock.now = base + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        await restarted.run_sync()

        assert db.readable(BOB_EMAIL) & set(files) == set()

    async def test_a_stale_read_held_in_memory_does_not_overwrite_a_newer_read_by_another_process(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """Process A reads the folder (date D) but cannot write the schedule, so its read is kept with a mark. Box moves
        the date to D+30 and logs it; process B, on the same store, takes that read over, reads the item for the event
        and writes D+30. A writes its older read later: D+30 stands, and Bob keeps the folder past D."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=2)
        collab = box_api.collaborate("f-proj", BOB, expires_at=ends)
        store = store_of(checkpoints)
        refuse = failing(store, "update_config", lambda key: key.startswith(EXPIRIES), RuntimeError("kv store unavailable"))
        a = await synced(box_api, db, checkpoints, config_service=store, ends=FAULTED_RUN)
        a.notify = AsyncMock()
        assert scheduled(checkpoints) == {}
        assert pending(checkpoints)["item:f-proj"]["event_type"] == expiry.EXPIRY_UNWRITTEN
        # A's walk settled: the stand-in keeps the date, so B's run reads events, not Box again.
        assert position(checkpoints) is not None
        later = ends + timedelta(days=30)
        box_api.end_on(collab, later)
        expiry_event(box_api, "UPDATE_COLLABORATION_EXPIRATION", "f-proj", collab, BOB)
        clock.now += timedelta(hours=1)
        refuse["on"] = False
        b = await ready_connector(db, checkpoints, config_service=store_of(checkpoints))
        since = len(box_api.requests)
        await b.run_sync()
        assert (f"/2.0/folders/{ROOT_ID}/items", ALICE) not in item_reads(box_api, since)
        assert scheduled(checkpoints) == {"f-proj": [[int(later.timestamp()), "USER", BOB]]}
        assert pending(checkpoints) == {}
        clock.now += timedelta(hours=1)
        await a.run_sync()
        assert scheduled(checkpoints) == {"f-proj": [[int(later.timestamp()), "USER", BOB]]}
        clock.now = ends + timedelta(minutes=5)

        await a.run_sync()
        await b.run_sync()

        assert PROJECT <= db.readable(BOB_EMAIL)
        assert db.removed_principals == []


class TestTheScheduleCannotBeRead:
    @pytest.mark.parametrize("shape", [
        "text", "list", "items-list", "items-null", "entry-as-dict", "one entry of another shape", "another kind of grantee",
    ])
    async def test_a_key_holding_a_value_of_another_shape_is_told_and_holds_back_only_its_own_items(
        self, box_api, db, checkpoints, clock, shape, caplog,
    ) -> None:
        """A key holds a value the store reads but this version cannot use: junk, a list, another version's entries, or
        one such entry among good ones. The dates in it are not known, which is not the same as none: its items' shares
        wait, the run is not complete, the owner is told, the log names the key, and the value is not written over. The
        other key's share still ends at its date."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=1)
        first, other = two_ids_in_different_shards("doc")
        for item in (first, other):
            box_api.add_file(item, f"{item}.txt", ALICE)
            box_api.collaborate(item, BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints)
        connector.notify = AsyncMock()
        stored = checkpoints.kv[key_of(other)]["items"]
        assert other in stored
        foreign = {
            "text": "not json at all", "list": [1, 2, 3], "items-list": {"items": [other]},
            "items-null": {"items": None, "version": 2},
            "entry-as-dict": {"items": {i: {"read_s": read_s, "expiring": dates} for i, (read_s, dates) in stored.items()}},
            "one entry of another shape": {"items": {**stored, "x": [None, None]}},
            "another kind of grantee": {"items": {**stored, "x": [1, [[2, "TEAM", "t-1"]]]}},
        }[shape]
        checkpoints.kv[key_of(other)] = copy.deepcopy(foreign)
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        caplog.set_level("WARNING", logger="test.box")

        assert await run(connector) == FAULTED_RUN

        assert first not in db.readable(BOB_EMAIL)
        assert other in db.readable(BOB_EMAIL)  # waits for its key, as the share of a key that cannot be read does
        assert connector._read_complete is False
        assert len(fault_notices(connector)) == 1
        assert logged_line(caplog.records, logging.WARNING, "box.expiry.schedule_shape_unknown").shards == [expiry.shard_of(other)]
        assert checkpoints.kv[key_of(other)] == foreign

    async def test_after_a_full_sync_a_share_in_a_key_of_another_shape_ends_at_its_date(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """The way out the notice names. A key holds another version's value, so the dates in it are not known. A full
        sync reads the item's date again; its key is not written over, so the read is kept with a mark. The share ends
        on its date, though each run builds its connector afresh and the key never takes a write. The file's other
        share, with a later date, stays. Once the key is removed the next run writes what is left, and is complete."""
        seed(box_api, db)
        ends, later = clock.now + timedelta(days=3), clock.now + timedelta(days=30)
        box_api.add_file("doc-x", "x.txt", ALICE)
        box_api.collaborate("doc-x", BOB, expires_at=ends)
        box_api.collaborate("doc-x", CAROL, expires_at=later)
        store = store_of(checkpoints)
        await synced(box_api, db, checkpoints, config_service=store)
        foreign = {"version": 2, "shares": {"doc-x": {"ends": int(ends.timestamp())}}}
        checkpoints.kv[key_of("doc-x")] = copy.deepcopy(foreign)
        clock.now += timedelta(hours=1)
        connector = await ready_connector(db, checkpoints, config_service=store)
        connector.notify = AsyncMock()
        await platform_full_sync(connector, checkpoints, db, partial=True)
        assert len(fault_notices(connector)) == 1
        assert pending(checkpoints)["item:doc-x"]["event_type"] == expiry.EXPIRY_UNWRITTEN
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        assert await run(await ready_connector(db, checkpoints, config_service=store)) == FAULTED_RUN

        assert "doc-x" not in db.readable(BOB_EMAIL)
        assert "doc-x" in db.readable(CAROL_EMAIL)
        assert checkpoints.kv[key_of("doc-x")] == foreign
        del checkpoints.kv[key_of("doc-x")]
        clock.now += timedelta(hours=1)
        connector = await ready_connector(db, checkpoints, config_service=store)
        connector.notify = AsyncMock()
        assert await run(connector) == ""
        assert scheduled(checkpoints) == {"doc-x": [[int(later.timestamp()), "USER", CAROL]]}
        assert pending(checkpoints) == {}
        assert connector._read_complete is True
        assert fault_notices(connector) == []

    async def test_a_full_sync_that_cannot_save_an_end_date_still_unlinks_what_box_no_longer_has(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """The store refuses a schedule key while the platform runs a full sync, and a file went from Box with no event.
        The end dates say nothing of what the sync did not see, so the file still goes. The owner is told once."""
        seed(box_api, db)
        store = store_of(checkpoints)
        connector = await synced(box_api, db, checkpoints, config_service=store)
        box_api.collaborate("f-proj", BOB, expires_at=clock.now + timedelta(days=1))
        assert "doc-top" in db.readable(ALICE_EMAIL)
        box_api.trash("doc-top")
        failing(store, "update_config", lambda key: key == key_of("f-proj"), ConnectionError("the store is down"))
        connector.notify = AsyncMock()

        await platform_full_sync(connector, checkpoints, db, partial=True)

        assert "doc-top" not in db.readable(ALICE_EMAIL)
        assert db.readable(ALICE_EMAIL) >= PROJECT
        assert connector.notify.await_count == len(fault_notices(connector)) == 1
        assert pending(checkpoints)["item:f-proj"]["event_type"] == expiry.EXPIRY_UNWRITTEN

    async def test_one_unreadable_schedule_key_keeps_no_other_keys_share(self, box_api, db, checkpoints, clock) -> None:
        """One of the keys raises on read. The shares in the other keys still end at their dates; the run is not
        complete, and the owner is told that the schedule could not be read. Once the key reads again, its share ends."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=1)
        first, other = two_ids_in_different_shards("doc")
        for item in (first, other):
            box_api.add_file(item, f"{item}.txt", ALICE)
            box_api.collaborate(item, BOB, expires_at=ends)
        store = store_of(checkpoints)
        broken = failing(store, "get_config", lambda key: key == key_of(other), RuntimeError("stored value cannot be read"))
        broken["on"] = False
        connector = await synced(box_api, db, checkpoints, config_service=store)
        connector.notify = AsyncMock()
        broken["on"] = True
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        assert await run(connector) == FAULTED_RUN

        assert first not in db.readable(BOB_EMAIL)
        # Its own key's share waits for the key: Box removed it, and nothing else reads the item.
        assert other in db.readable(BOB_EMAIL)
        assert connector._read_complete is False
        assert len(fault_notices(connector)) == 1
        broken["on"] = False
        clock.now += timedelta(hours=1)

        await connector.run_sync()

        assert db.readable(BOB_EMAIL) & {first, other} == set()
        assert connector._read_complete is True
        assert scheduled(checkpoints) == {}

    async def test_a_run_that_cannot_read_the_schedule_does_not_end_as_complete(self, box_api, db, checkpoints, clock) -> None:
        """Every key raises on read: no date can be acted on, so the share keeps its grant past its date. The run is
        not complete, and the owner is told once a run, naming the schedule and the store."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=1)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        store = store_of(checkpoints)
        broken = failing(store, "get_config", lambda key: key.startswith(EXPIRIES), RuntimeError("stored value cannot be read"))
        broken["on"] = False
        connector = await synced(box_api, db, checkpoints, config_service=store)
        connector.notify = AsyncMock()
        broken["on"] = True
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        assert await run(connector) == FAULTED_RUN

        assert PROJECT <= db.readable(BOB_EMAIL)
        assert connector._read_complete is False
        [notice] = fault_notices(connector)
        assert notice["severity"].name == "WARNING"
        assert notice["type"].name == "CONNECTOR_WARNING"
        assert "end dates of Box shares" in notice["message"]
        assert "key-value store" in notice["message"]
        broken["on"] = False
        await connector.run_sync()
        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert len(fault_notices(connector)) == 1

    async def test_a_schedule_key_that_cannot_be_read_holds_no_other_change(self, box_api, db, checkpoints, clock) -> None:
        """A key the store cannot decode holds an item with a dated share; an event reads that item again, then Alice
        moves doc-in out of the folder Bob reads through an undated share. The stream moves on past both events: the
        read whose dates the key cannot take is kept as a mark, and the move is applied."""
        seed(box_api, db)
        box_api.collaborate("f-proj", BOB)
        item = "doc-x"
        box_api.add_file(item, "x.txt", ALICE)
        box_api.collaborate(item, BOB, expires_at=clock.now + timedelta(days=30))
        store = store_of(checkpoints)
        broken = failing(store, "get_config", lambda key: key == key_of(item), ConnectionError("stored value cannot be decoded"))
        broken["on"] = False
        connector = await synced(box_api, db, checkpoints, config_service=store)
        connector.notify = AsyncMock()
        assert "doc-in" in db.readable(BOB_EMAIL)
        broken["on"] = True
        invite = box_api.collaborate(item, CAROL)
        collab_event(box_api, "COLLABORATION_INVITE", item, invite, CAROL)
        clock.now += timedelta(hours=1)
        assert await run(connector) == FAULTED_RUN
        assert item in db.readable(CAROL_EMAIL)
        assert pending(checkpoints)[f"item:{item}"]["event_type"] == expiry.EXPIRY_UNWRITTEN
        move_out(box_api, "doc-in")
        clock.now += timedelta(hours=1)

        assert await run(connector) == FAULTED_RUN

        assert "doc-in" not in db.readable(BOB_EMAIL)
        assert item in db.readable(BOB_EMAIL)
        assert position(checkpoints) == box_api.stream_head

    async def test_a_key_the_store_cannot_decode_does_not_hold_the_event_stream(self, box_api, db, checkpoints, clock) -> None:
        seed(box_api, db)
        item = "doc-x"
        box_api.add_file(item, "x.txt", ALICE)
        box_api.collaborate(item, BOB, expires_at=clock.now + timedelta(days=30))
        store = store_of(checkpoints)
        broken = failing(store, "get_config", lambda key: key == key_of(item), ConnectionError("stored value cannot be decoded"))
        broken["on"] = False
        connector = await synced(box_api, db, checkpoints, config_service=store)
        connector.notify = AsyncMock()
        start = position(checkpoints)
        assert start is not None
        broken["on"] = True
        invite = box_api.collaborate(item, CAROL)
        collab_event(box_api, "COLLABORATION_INVITE", item, invite, CAROL)
        clock.now += timedelta(hours=1)
        assert await run(connector) == FAULTED_RUN
        after_first = position(checkpoints)
        other = box_api.collaborate("doc-top", DAN)
        collab_event(box_api, "COLLABORATION_INVITE", "doc-top", other, DAN)
        clock.now += timedelta(hours=1)

        assert await run(connector) == FAULTED_RUN

        assert item in db.readable(CAROL_EMAIL)
        assert "doc-top" in db.readable(DAN_EMAIL)
        assert after_first not in (None, start)
        assert position(checkpoints) == box_api.stream_head
        assert connector._read_complete is False

    async def test_a_key_the_store_cannot_decode_does_not_keep_a_full_sync_from_settling(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """The dated item's key cannot be read or written from the first full sync on. The walk still settles (the
        read is kept as a mark), each run is not complete and says why, and once the key can be written its date is."""
        seed(box_api, db)
        item = "doc-x"
        box_api.add_file(item, "x.txt", ALICE)
        ends = clock.now + timedelta(days=30)
        box_api.collaborate(item, BOB, expires_at=ends)
        store = store_of(checkpoints)
        broken = failing(store, "get_config", lambda key: key == key_of(item), ConnectionError("stored value cannot be decoded"))
        connector = await ready_connector(db, checkpoints, config_service=store)
        connector.notify = AsyncMock()
        outcomes = []
        for _ in range(3):
            outcomes.append((await run(connector), connector._read_complete, position(checkpoints) is not None))
            clock.now += timedelta(hours=1)

        assert item in db.readable(BOB_EMAIL)
        assert outcomes == [(FAULTED_RUN, False, True)] * 3
        assert len(fault_notices(connector)) == 3
        broken["on"] = False

        await connector.run_sync()

        assert scheduled(checkpoints) == {item: [[int(ends.timestamp()), "USER", BOB]]}
        assert pending(checkpoints) == {}
        assert connector._read_complete is True
        assert checkpoints.cursor() is not None

    async def test_with_a_new_connector_each_run_the_stream_moves_on(self, box_api, db, checkpoints, clock) -> None:
        """As a key the store cannot decode above, with a new connector each run: each takes over the read kept with
        its mark, so no run reads the item again for it, and the stream moves on."""
        seed(box_api, db)
        box_api.collaborate("f-proj", BOB)
        item = "doc-x"
        box_api.add_file(item, "x.txt", ALICE)
        box_api.collaborate(item, BOB, expires_at=clock.now + timedelta(days=30))
        store = store_of(checkpoints)
        broken = failing(store, "get_config", lambda key: key == key_of(item), ConnectionError("stored value cannot be decoded"))
        broken["on"] = False
        await synced(box_api, db, checkpoints, config_service=store)
        broken["on"] = True
        invite = box_api.collaborate(item, CAROL)
        collab_event(box_api, "COLLABORATION_INVITE", item, invite, CAROL)
        clock.now += timedelta(hours=1)
        outcomes = [await run(await ready_connector(db, checkpoints, config_service=store))]
        move_out(box_api, "doc-in")
        reads = []
        for _ in range(2):
            clock.now += timedelta(hours=1)
            since = len(box_api.requests)
            outcomes.append(await run(await ready_connector(db, checkpoints, config_service=store)))
            reads.append([p for p, _ in item_reads(box_api, since) if p.startswith(f"/2.0/files/{item}")])

        assert outcomes == [FAULTED_RUN] * 3
        assert "doc-in" not in db.readable(BOB_EMAIL)
        assert item in db.readable(CAROL_EMAIL)
        assert position(checkpoints) == box_api.stream_head
        assert reads == [[], []]

    async def test_with_a_new_connector_each_run_no_read_its_key_refused_waits_behind_the_others(
        self, box_api, db, checkpoints, clock, monkeypatch,
    ) -> None:
        """Three files in one key that never takes a write, a new connector each run, and at most 2 items read again a
        run for end dates. The two files that come first in id order are shared for a year, the last for 3 days. Before
        that date no run reads any of the three; at it, the first run ends the last file's share, reading only that
        file."""
        monkeypatch.setattr(expiry, "EXPIRY_READS_PER_RUN", 2)
        seed(box_api, db)
        files = sorted(ids_in_one_shard("doc", 3))
        near, far = clock.now + timedelta(days=3), clock.now + timedelta(days=365)
        for item in files:
            box_api.add_file(item, f"{item}.txt", ALICE)
            box_api.collaborate(item, BOB, expires_at=near if item == files[-1] else far)
        store = store_of(checkpoints)
        failing(store, "get_config", lambda key: key == key_of(files[0]), ConnectionError("stored value cannot be decoded"))
        await synced(box_api, db, checkpoints, config_service=store, ends=FAULTED_RUN)
        assert {k for k, m in pending(checkpoints).items() if m["event_type"] == expiry.EXPIRY_UNWRITTEN} == {
            f"item:{item}" for item in files}

        async def a_run() -> tuple[list[str], list[str]]:
            clock.now += timedelta(hours=1)
            since = len(box_api.requests)
            assert await run(await ready_connector(db, checkpoints, config_service=store)) == FAULTED_RUN
            return (sorted(db.readable(BOB_EMAIL) & set(files)),
                    [p for p, _ in item_reads(box_api, since) if p.split("/")[3] in files])

        before = [await a_run() for _ in range(3)]
        clock.now = near + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        after = [await a_run() for _ in range(3)]

        assert before == [(files, [])] * 3
        last = files[-1]
        assert after == [(files[:2], [f"/2.0/files/{last}", f"/2.0/files/{last}/collaborations"]), (files[:2], []),
                         (files[:2], [])]

    async def test_with_a_new_connector_each_run_dates_past_the_cap_in_a_bad_key_grant_nothing_and_are_read_in_turn(
        self, box_api, db, checkpoints, clock, monkeypatch,
    ) -> None:
        """As above, with one date for all three files, one more than a run reads again. The first run after it leaves
        none of them to Bob; it reads two, and the next run the third."""
        monkeypatch.setattr(expiry, "EXPIRY_READS_PER_RUN", 2)
        seed(box_api, db)
        files = sorted(ids_in_one_shard("doc", 3))
        ends = clock.now + timedelta(days=3)
        for item in files:
            box_api.add_file(item, f"{item}.txt", ALICE)
            box_api.collaborate(item, BOB, expires_at=ends)
        store = store_of(checkpoints)
        failing(store, "get_config", lambda key: key == key_of(files[0]), ConnectionError("stored value cannot be decoded"))
        await synced(box_api, db, checkpoints, config_service=store, ends=FAULTED_RUN)
        assert set(files) <= db.readable(BOB_EMAIL)
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        runs = []
        for _ in range(3):
            since = len(box_api.requests)
            assert await run(await ready_connector(db, checkpoints, config_service=store)) == FAULTED_RUN
            runs.append((sorted(db.readable(BOB_EMAIL) & set(files)),
                         sorted({p.split("/")[3] for p, _ in item_reads(box_api, since)} & set(files))))
            clock.now += timedelta(hours=1)

        assert runs == [([], files[:2]), ([], files[2:]), ([], [])]
        assert pending(checkpoints) == {}

    @pytest.mark.parametrize("outage", ["the item cannot be read", "Box refuses the app's sign-in"])
    async def test_a_restarted_process_ends_a_share_its_key_refused_while_box_cannot_be_read(
        self, box_api, db, checkpoints, clock, monkeypatch, outage,
    ) -> None:
        """The key never took the end dates of Project's two shares, so only the mark on the folder keeps them. The
        process restarts, and at Bob's date Box cannot be read, for that folder or at all. His share still goes at once,
        as one whose date its key holds; Carol's, with a later date, stays. The read stays owed, and is made once Box
        answers."""
        seed(box_api, db)
        ends, later = clock.now + timedelta(days=3), clock.now + timedelta(days=30)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        box_api.collaborate("f-proj", CAROL, expires_at=later)
        store = store_of(checkpoints)
        failing(store, "update_config", lambda key: key.startswith(EXPIRIES), RuntimeError("kv store unavailable"))
        await synced(box_api, db, checkpoints, config_service=store, ends=FAULTED_RUN)
        assert scheduled(checkpoints) == {}
        assert PROJECT <= db.readable(BOB_EMAIL)
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        restarted = await ready_connector(db, checkpoints, config_service=store)
        restarted.notify = AsyncMock()
        if outage == "the item cannot be read":
            box_api.fail("GET", "/2.0/folders/f-proj", 500, times=8)
        else:
            token_age(monkeypatch, 600)
            box_api.expire("tok-1")
            box_api.fail("POST", "/oauth2/token", 400, times=10_000)

        await run(restarted)

        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert PROJECT <= db.readable(ALICE_EMAIL) & db.readable(CAROL_EMAIL)
        assert [(item, kind) for item, kind, _ in db.removed_principals] == [("f-proj", "USER")]
        assert pending(checkpoints)["item:f-proj"]["narrowing"] is True
        box_api.faults.clear()
        clock.now += timedelta(hours=1)
        since = len(box_api.requests)
        await run(await ready_connector(db, checkpoints, config_service=store))
        assert ("/2.0/folders/f-proj/collaborations", ALICE) in item_reads(box_api, since)
        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert pending(checkpoints)["item:f-proj"]["dates"][1] == [[int(later.timestamp()), "USER", CAROL]]

    async def test_marks_that_cannot_be_read_are_told_as_they_may_keep_an_end_date(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """The key never took Bob's end date, so only the mark on the folder keeps it, and after a restart the marks
        cannot be read. The share waits, the run is not complete, and the owner is told. Once they read, it ends."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=3)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        store = store_of(checkpoints)
        refuse = failing(store, "update_config", lambda key: key.startswith(EXPIRIES), RuntimeError("kv store unavailable"))
        await synced(box_api, db, checkpoints, config_service=store, ends=FAULTED_RUN)
        refuse["on"] = False
        unread = failing(store, "get_config", lambda key: key == MARKS, ConnectionError("stored value cannot be decoded"))
        restarted = await ready_connector(db, checkpoints, config_service=store)
        restarted.notify = AsyncMock()
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        assert await run(restarted) == FAULTED_RUN

        assert PROJECT <= db.readable(BOB_EMAIL)
        assert restarted._read_complete is False
        assert len(fault_notices(restarted)) == 1
        unread["on"] = False
        clock.now += timedelta(hours=1)
        assert await run(restarted) == ""
        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert restarted._read_complete is True

    async def test_a_date_only_the_marks_keep_ends_in_the_run_that_can_first_read_them_as_it_ends(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """As above, and the store answers again before the run ends: the run's last pass over the end dates reads the
        marks first, so the share ends in this run and not in the next."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=3)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        store = store_of(checkpoints)
        failing(store, "update_config", lambda key: key.startswith(EXPIRIES), RuntimeError("kv store unavailable"))
        await synced(box_api, db, checkpoints, config_service=store, ends=FAULTED_RUN)
        unread = failing(store, "get_config", lambda key: key == MARKS, ConnectionError("stored value cannot be decoded"))
        restarted = await ready_connector(db, checkpoints, config_service=store)
        last_pass = restarted._end_shares_left_unread
        still_shared = []

        async def store_is_back() -> None:
            still_shared.append(db.readable(BOB_EMAIL) >= PROJECT)
            unread["on"] = False
            await last_pass()

        restarted._end_shares_left_unread = store_is_back
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        await run(restarted)

        assert still_shared == [True]
        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert PROJECT <= db.readable(ALICE_EMAIL)

    @pytest.mark.parametrize("dates", ["kept with the mark", "lost to an older version"])
    async def test_a_mark_on_an_item_with_an_unwritten_end_date_is_not_given_up(
        self, box_api, db, checkpoints, clock, dates,
    ) -> None:
        """Bob's invite, with an end date, waits for its own read of the folder, which Box refuses. A run that lists again reads
        the date, and its key refuses it, so it is kept with the invite's mark. An invite's mark is given up after five
        failed runs; not this one. An older version of the connector (a rollback) writes marks back without the dates
        kept with them, and then the read the mark asks for is the only way left to the date. Each run builds its
        connector afresh. Once Box answers, the date is known again and the share ends on it."""
        seed(box_api, db)
        store = store_of(checkpoints)
        connector = await synced(box_api, db, checkpoints, config_service=store)
        ends = clock.now + timedelta(days=9)
        invite = box_api.collaborate("f-proj", BOB, expires_at=ends)
        collab_event(box_api, "COLLABORATION_INVITE", "f-proj", invite, BOB)
        box_api.fail("GET", "/2.0/folders/f-proj", 500, times=10_000)
        refuse = failing(store, "update_config", lambda key: key.startswith(EXPIRIES), RuntimeError("kv store unavailable"))
        clock.now += timedelta(hours=1)
        await run(connector)
        checkpoints.sync_points.clear()
        await run(connector)
        assert PROJECT <= db.readable(BOB_EMAIL)
        assert scheduled(checkpoints) == {}
        [mark] = checkpoints.kv[MARKS]["marks"]
        assert (mark["id"], mark["event_type"]) == ("f-proj", "COLLABORATION_INVITE")
        assert mark["dates"][1] == [[int(ends.timestamp()), "USER", BOB]]
        if dates == "lost to an older version":
            del mark["dates"]
        for _ in range(MAX_MARK_ATTEMPTS + 1):
            clock.now += timedelta(hours=1)
            await run(await ready_connector(db, checkpoints, config_service=store))
        box_api.faults.clear()
        refuse["on"] = False
        for _ in range(40):  # a mark that kept failing may be tried less often than every run
            clock.now += timedelta(hours=1)
            await run(await ready_connector(db, checkpoints, config_service=store))
            if scheduled(checkpoints):
                break
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        await run(await ready_connector(db, checkpoints, config_service=store))

        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert PROJECT <= db.readable(ALICE_EMAIL)

    async def test_a_file_found_at_someones_root_waits_until_its_end_date_can_be_kept(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """Bob joins PipesHub while the store takes neither the schedule nor the marks. A file only he can open is not stored:
        nothing would know when its share ends. The first run that can keep the date stores it, and it ends then."""
        seed(box_api, db)
        files_from_outside(box_api, "doc-ext")
        ends = clock.now + timedelta(days=2)
        box_api.collaborate("doc-ext", BOB, expires_at=ends)
        db.active_emails.discard(BOB_EMAIL)
        store = store_of(checkpoints)
        connector = await synced(box_api, db, checkpoints, config_service=store)
        connector.notify = AsyncMock()
        db.active_emails.add(BOB_EMAIL)
        refuse = failing(store, "update_config", lambda key: key.startswith(EXPIRIES) or key == MARKS, RuntimeError("kv store unavailable"))
        await run(connector)
        assert "doc-ext" not in db.records
        refuse["on"] = False
        clock.now += timedelta(hours=1)
        await run(connector)
        assert "doc-ext" in db.readable(BOB_EMAIL)
        restarted = await ready_connector(db, checkpoints, config_service=store_of(checkpoints))
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        await run(restarted)

        assert "doc-ext" not in db.readable(BOB_EMAIL)

    async def test_a_date_read_after_another_items_read_was_kept_with_its_mark_is_kept_too(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """Two keys refuse writes. Project's read is kept with its mark already when Bob joins a group with a dated share of
        a file, whose read comes after the run's events. A restarted process ends that share at its date."""
        seed(box_api, db)
        files_from_outside(box_api, "doc-ext")
        ends = clock.now + timedelta(days=2)
        box_api.add_group("g-new", "New", ())
        box_api.collaborate("doc-ext", "g-new", kind="group", expires_at=ends)
        shared = box_api.collaborate("f-proj", CAROL)
        store = store_of(checkpoints)
        connector = await synced(box_api, db, checkpoints, config_service=store)
        connector.notify = AsyncMock()
        failing(store, "update_config", lambda key: key in (key_of("doc-ext"), key_of("f-proj")), RuntimeError("kv store refuses this key"))
        box_api.end_on(shared, ends + timedelta(days=20))
        expiry_event(box_api, "COLLABORATION_EXPIRATION", "f-proj", shared, CAROL)
        clock.now += timedelta(hours=1)
        await run(connector)
        assert "dates" in pending(checkpoints)["item:f-proj"]
        box_api.memberships["g-new"].append(BOB)
        box_api.add_event("GROUP_ADD_USER", mini(box_api, BOB), additional_details={"group_id": "g-new", "group_name": "New"})
        clock.now += timedelta(hours=1)
        await run(connector)
        assert "doc-ext" in db.readable(BOB_EMAIL)
        restarted = await ready_connector(db, checkpoints, config_service=store_of(checkpoints))
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        await run(restarted)

        assert "doc-ext" not in db.readable(BOB_EMAIL)

    @pytest.mark.parametrize("when", ["at the full sync", "by an event"])
    async def test_a_date_held_by_the_process_ends_while_its_key_still_refuses_writes(
        self, box_api, db, checkpoints, clock, when,
    ) -> None:
        """One process, no restart: the run that reads Bob's end date cannot write the schedule, and the store refuses
        schedule writes through the date (it reads fine). What the process holds ends the share on its date."""
        seed(box_api, db)
        store = store_of(checkpoints)
        refuse = failing(store, "update_config", lambda key: key.startswith(EXPIRIES), RuntimeError("kv store unavailable"))
        ends = clock.now + timedelta(days=3)
        if when == "at the full sync":
            box_api.collaborate("f-proj", BOB, expires_at=ends)
            connector = await synced(box_api, db, checkpoints, config_service=store, ends=FAULTED_RUN)
        else:
            refuse["on"] = False
            collab = box_api.collaborate("f-proj", BOB)
            connector = await synced(box_api, db, checkpoints, config_service=store)
            box_api.end_on(collab, ends)
            expiry_event(box_api, "COLLABORATION_EXPIRATION", "f-proj", collab, BOB)
            refuse["on"] = True
            clock.now += timedelta(hours=1)
            assert await run(connector) == FAULTED_RUN
        assert scheduled(checkpoints) == {}
        assert PROJECT <= db.readable(BOB_EMAIL)
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        assert await run(connector) == FAULTED_RUN

        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert PROJECT <= db.readable(ALICE_EMAIL)

    async def test_a_removal_the_graph_refuses_on_a_stand_in_mark_is_kept_when_the_key_takes_the_read(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """The full sync cannot write Bob's end date, so the read is kept with a mark. At the date Box cannot be read
        and the graph refuses the removal, which goes on that mark. The key takes writes again in that run, and so the
        read: the mark stays, with the removal, and the share goes once the graph takes it."""
        seed(box_api, db)
        store = store_of(checkpoints)
        refuse = failing(store, "update_config", lambda key: key.startswith(EXPIRIES), RuntimeError("kv store unavailable"))
        ends = clock.now + timedelta(days=3)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        connector = await synced(box_api, db, checkpoints, config_service=store, ends=FAULTED_RUN)
        assert pending(checkpoints)["item:f-proj"]["event_type"] == expiry.EXPIRY_UNWRITTEN
        refuse["on"] = False
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        box_api.fail("GET", "/2.0/folders/f-proj", 500, times=8)
        db.failing.add("remove_principal_grant")
        await run(connector)
        assert PROJECT <= db.readable(BOB_EMAIL)
        assert pending(checkpoints)["item:f-proj"]["revocations"] == [["USER", BOB]]
        db.failing.clear()
        clock.now += timedelta(hours=1)

        await run(connector)

        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert PROJECT <= db.readable(ALICE_EMAIL)

    @pytest.mark.parametrize("when", ["at the full sync", "by an event, then a restart"])
    async def test_a_refused_schedule_write_is_made_good_by_a_later_run(self, box_api, db, checkpoints, clock, when) -> None:
        """The run that reads the date cannot write the schedule: its read is kept with a mark, and the run is not
        complete. Once the store takes writes again, the date is written with no read of the item, by the same process
        or by a restarted one that takes the read over from the marks, and the share ends on it."""
        seed(box_api, db)
        store = store_of(checkpoints)
        refuse = failing(store, "update_config", lambda key: key.startswith(EXPIRIES), RuntimeError("kv store unavailable"))
        ends = clock.now + timedelta(days=3)
        if when == "at the full sync":
            box_api.collaborate("f-proj", BOB, expires_at=ends)
            connector = await synced(box_api, db, checkpoints, config_service=store, ends=FAULTED_RUN)
        else:
            refuse["on"] = False
            collab = box_api.collaborate("f-proj", BOB)
            connector = await synced(box_api, db, checkpoints, config_service=store)
            box_api.end_on(collab, ends)
            expiry_event(box_api, "COLLABORATION_EXPIRATION", "f-proj", collab, BOB)
            refuse["on"] = True
            clock.now += timedelta(hours=1)
            assert await run(connector) == FAULTED_RUN
            assert position(checkpoints) == box_api.stream_head
        assert connector._read_complete is False
        assert scheduled(checkpoints) == {}
        assert pending(checkpoints)["item:f-proj"]["event_type"] == expiry.EXPIRY_UNWRITTEN
        refuse["on"] = False
        if when != "at the full sync":
            connector = await ready_connector(db, checkpoints, config_service=store)
        clock.now += timedelta(hours=1)
        since = len(box_api.requests)
        await connector.run_sync()
        assert [p for p, _ in item_reads(box_api, since) if p.startswith("/2.0/folders/f-proj")] == []
        assert scheduled(checkpoints) == {"f-proj": [[int(ends.timestamp()), "USER", BOB]]}
        assert pending(checkpoints) == {}
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        await connector.run_sync()

        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert PROJECT <= db.readable(ALICE_EMAIL)

    async def test_a_restarted_process_takes_over_a_date_the_full_sync_could_not_write(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """The full sync reads the date but cannot write it, and the process stops (what it held is gone). The next
        process does not walk again: it writes the date kept with the mark, and the share ends on it."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=2)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        store = store_of(checkpoints)
        refuse = failing(store, "update_config", lambda key: key.startswith(EXPIRIES), RuntimeError("kv store unavailable"))
        await synced(box_api, db, checkpoints, config_service=store, ends=FAULTED_RUN)
        refuse["on"] = False
        restarted = await ready_connector(db, checkpoints, config_service=store)
        clock.now += timedelta(hours=1)
        since = len(box_api.requests)
        await restarted.run_sync()
        assert (f"/2.0/folders/{ROOT_ID}/items", ALICE) not in item_reads(box_api, since)
        assert scheduled(checkpoints) == {"f-proj": [[int(ends.timestamp()), "USER", BOB]]}
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        await restarted.run_sync()

        assert db.readable(BOB_EMAIL) & PROJECT == set()

    async def test_a_walk_whose_end_dates_cannot_be_kept_anywhere_does_not_settle(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """Neither the schedule nor the marks can be written at the full sync, and the process then stops. The walk
        stays owed, so the next process walks again, learns the date, and the share ends on it."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=2)
        box_api.collaborate("f-proj", BOB, expires_at=ends)
        store = store_of(checkpoints)
        refuse = failing(
            store, "update_config", lambda key: key.startswith(EXPIRIES) or key == MARKS, RuntimeError("kv store unavailable"),
        )
        connector = await ready_connector(db, checkpoints, config_service=store)
        connector.notify = AsyncMock()

        assert await run(connector) == FAULTED_RUN

        assert position(checkpoints) is None
        assert connector._read_complete is False
        refuse["on"] = False
        restarted = await ready_connector(db, checkpoints, config_service=store)
        clock.now += timedelta(hours=1)
        since = len(box_api.requests)
        await restarted.run_sync()
        assert (f"/2.0/folders/{ROOT_ID}/items", ALICE) in item_reads(box_api, since)
        assert scheduled(checkpoints) == {"f-proj": [[int(ends.timestamp()), "USER", BOB]]}
        assert position(checkpoints) is not None
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        await restarted.run_sync()

        assert db.readable(BOB_EMAIL) & PROJECT == set()
