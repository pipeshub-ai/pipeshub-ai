"""The one catch-up a connector set up before end dates were kept owes (``BoxConnector._catch_up_share_history``): the
share history (Box's ``admin_logs``, up to a year) read again from the start, end-date events first, so a share given
with a date before the update is read again and ends on its date. It starts once per connector, goes on where a stop
left it, keeps to the run's history pages and replay reads, and tells the owner when it starts and when it is done.

An "upgraded" connector is one whose full sync ran before the update: its replay finished, and it kept no end date and
no catch-up state. Each test builds one by running a full sync, then removing the dates and the catch-up key.
"""

from __future__ import annotations

import contextlib
import logging
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    ready_connector,
)
from box_expiry_worlds import (
    ALICE,
    ALICE_EMAIL,
    BOB,
    BOB_EMAIL,
    EXPIRIES,
    FAULTED_RUN,
    MARKS,
    PROJECT,
    Clock,
    collab_event,
    expiry_event,
    failing,
    fault_notices,
    item_reads,
    notices,
    run,
    seed,
    store_of,
    synced,
)
from box_expiry_worlds import scheduled as scheduled_in
from box_walk_worlds import platform_full_sync_ends as platform_full_sync
from box_walk_worlds import runner_graph, stored_outcome

from app.config.constants.arangodb import AppStatus
from app.connectors.core.base.connector.failure_notices import INCOMPLETE
from app.connectors.core.sync.sync_runner import run_sync_task
from app.connectors.sources.box import events, expiry
from app.connectors.sources.box.connector import (
    CATCH_UP_KEY,
    EXPIRY_HISTORY_TYPES,
    INCOMPLETE_RUNS_BEFORE_NOTICE,
    SHARE_HISTORY_TYPES,
    BoxConnector,
)

CATCH_UP = f"/services/connectors/{CONNECTOR_ID}/{CATCH_UP_KEY}"
STARTED = "reading Box's sharing history again"
DONE = "finished reading Box's sharing history again"
MORE = "Box has more changes than one sync reads."


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(expiry, "utc_now", clock.utc_now)
    return clock


def scheduled(checkpoints: FakeCheckpointStore) -> dict:
    return scheduled_in(checkpoints.kv)


def upgrade(checkpoints: FakeCheckpointStore) -> None:
    """What a connector synced before the update holds: no end date, and no catch-up state."""
    for key in [k for k in checkpoints.kv if k.startswith(EXPIRIES) or k == CATCH_UP]:
        del checkpoints.kv[key]


async def upgraded(db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore) -> BoxConnector:
    """The update's first process on a connector synced before it (``upgrade``): a new connector, as a deploy starts
    one, on the same store."""
    upgrade(checkpoints)
    connector = await ready_connector(db, checkpoints, config_service=store_of(checkpoints))
    connector.notify = AsyncMock()
    return connector


def history_reads(api: FakeBoxApi, since: int) -> list[tuple[str, str]]:
    """The share-history pages read after the first ``since`` requests: (position, the event types asked for)."""
    return [(r.query.get("stream_position", ""), r.query.get("event_type", "")) for r in api.requests[since:]
            if r.path == "/2.0/events" and r.query.get("stream_type") == "admin_logs"]


def dated_files(api: FakeBoxApi, count: int, ends: Any) -> list[str]:  # noqa: ANN401
    """Files of Alice's, each shared with Bob with an end date, the invite logged in the history."""
    files = []
    for n in range(count):
        item = f"doc-h{n}"
        api.add_file(item, f"{item}.txt", ALICE)
        collab = api.collaborate(item, BOB, expires_at=ends)
        collab_event(api, "COLLABORATION_INVITE", item, collab, BOB)
        files.append(item)
    return files


async def platform_run(connector: BoxConnector, db: FakeBoxRecordsDb) -> tuple[str, str]:
    """One regular run as the platform makes it: the outcome it stores, and what the card says was not read."""
    graph, connector.last_sync_summary = runner_graph(db), None
    with contextlib.suppress(RuntimeError):
        await run_sync_task(
            connector, CONNECTOR_ID, graph, logging.getLogger("test.box.runner"), start_status=AppStatus.SYNCING.value,
        )
    return stored_outcome(graph), (connector.last_sync_summary or {}).get("skipped", "")


class TestTheCatchUp:
    async def test_an_old_dated_invite_is_learned_once_and_the_share_ends_on_its_date(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """Bob's share of Project was given with an end date before the update: the history holds its invite, and the
        connector kept no date. The first run after the update reads the history again (the end-date events first),
        reads the folder, and learns the date; it ends in that run, so only the end notice is sent."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=3)
        collab = box_api.collaborate("f-proj", BOB, expires_at=ends)
        collab_event(box_api, "COLLABORATION_INVITE", "f-proj", collab, BOB)
        await synced(box_api, db, checkpoints)
        connector = await upgraded(db, checkpoints)
        clock.now += timedelta(hours=1)
        since = len(box_api.requests)

        await connector.run_sync()

        assert scheduled(checkpoints) == {"f-proj": [[int(ends.timestamp()), "USER", BOB]]}
        reads = history_reads(box_api, since)
        assert reads[0] == ("0", ",".join(EXPIRY_HISTORY_TYPES))
        assert [position for position, _ in reads].count("0") == 2
        assert checkpoints.kv[CATCH_UP]["state"] == "done"
        assert notices(connector, STARTED) == []
        assert len(notices(connector, DONE)) == 1
        since = len(box_api.requests)
        await connector.run_sync()
        assert history_reads(box_api, since) == []
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)

        await connector.run_sync()

        assert db.readable(BOB_EMAIL) & PROJECT == set()
        assert len(notices(connector, DONE)) == 1

    async def test_an_old_date_set_on_an_old_share_is_learned(self, box_api, db, checkpoints, clock) -> None:
        """The share was given without a date, and the date set later, both before the update: the history's
        ``COLLABORATION_EXPIRATION`` is what names it."""
        seed(box_api, db)
        collab = box_api.collaborate("f-proj", BOB)
        ends = clock.now + timedelta(days=3)
        box_api.end_on(collab, ends)
        expiry_event(box_api, "COLLABORATION_EXPIRATION", "f-proj", collab, BOB)
        await synced(box_api, db, checkpoints)
        connector = await upgraded(db, checkpoints)
        clock.now += timedelta(hours=1)

        await connector.run_sync()

        assert scheduled(checkpoints) == {"f-proj": [[int(ends.timestamp()), "USER", BOB]]}
        assert PROJECT <= db.readable(BOB_EMAIL)
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        await connector.run_sync()
        assert db.readable(BOB_EMAIL) & PROJECT == set()

    async def test_a_new_connector_reads_the_history_once(self, box_api, db, checkpoints, clock) -> None:
        """A connector set up on this version replays the history from the start in its first full sync, with the
        end-date types: no catch-up is owed, and nothing is read twice."""
        seed(box_api, db)
        dated_files(box_api, 3, clock.now + timedelta(days=3))
        connector = await ready_connector(db, checkpoints, config_service=store_of(checkpoints))
        connector.notify = AsyncMock()

        await connector.run_sync()

        reads = history_reads(box_api, 0)
        from_start = [types.split(",") for position, types in reads if position == "0"]
        assert len(from_start) == 1
        assert {"COLLABORATION_EXPIRATION", "UPDATE_COLLABORATION_EXPIRATION", "COLLABORATION_INVITE"} <= set(from_start[0])
        assert ",".join(EXPIRY_HISTORY_TYPES) not in [types for _, types in reads]
        assert checkpoints.kv[CATCH_UP] == {"state": "done"}
        assert notices(connector, STARTED) == notices(connector, DONE) == []
        clock.now += timedelta(hours=1)
        since = len(box_api.requests)
        await connector.run_sync()
        assert history_reads(box_api, since) == []

    async def test_it_starts_once_whichever_process_comes_first(self, box_api, db, checkpoints, clock) -> None:
        """Two processes on one store find no catch-up state at the same time: one creates it, the other reads that
        one, and a move made from a position another process has moved past changes nothing."""
        seed(box_api, db)
        await synced(box_api, db, checkpoints)
        upgrade(checkpoints)
        a = await ready_connector(db, checkpoints, config_service=store_of(checkpoints))
        b = await ready_connector(db, checkpoints, config_service=store_of(checkpoints))

        first, second = await a._catch_up_share_history(), await b._catch_up_share_history()

        assert first == second == {"state": "running", "stage": "expiry", "position": "0", "told": False}
        assert await a._move_catch_up({"stage": "expiry", "position": "0"}, {"position": "7"}) is True
        assert await b._move_catch_up({"stage": "expiry", "position": "0"}, {"position": "9"}) is False
        assert checkpoints.kv[CATCH_UP]["position"] == "7"

    async def test_a_stop_part_way_goes_on_where_it_stopped(self, box_api, db, checkpoints, clock, monkeypatch) -> None:
        """The catch-up's run fails on its third history page. The next process does not start again from the start:
        it reads from that page on, and every share's date is learned."""
        monkeypatch.setattr(BoxConnector, "SHARE_HISTORY_PAGES", 10)
        seed(box_api, db)
        box_api.page_cap["/2.0/events"] = 1
        ends = clock.now + timedelta(days=3)
        files = dated_files(box_api, 4, ends)
        await synced(box_api, db, checkpoints)
        connector = await upgraded(db, checkpoints)
        # The end-date stage reads one empty page; the grants stage's second page is the run's third.
        box_api.fail("GET", "/2.0/events", 503, times=5, query={"stream_type": "admin_logs", "stream_position": "1"})
        clock.now += timedelta(hours=1)
        since = len(box_api.requests)

        await run(connector)

        assert [p for p, _ in history_reads(box_api, since)][:2] == ["0", "0"]
        assert checkpoints.kv[CATCH_UP]["stage"] == "grants"
        assert checkpoints.kv[CATCH_UP]["position"] == "1"
        assert len(notices(connector, STARTED)) == 1
        box_api.faults.clear()
        restarted = await ready_connector(db, checkpoints, config_service=store_of(checkpoints))
        restarted.notify = AsyncMock()
        clock.now += timedelta(hours=1)
        since = len(box_api.requests)

        await restarted.run_sync()

        assert "0" not in [p for p, _ in history_reads(box_api, since)]
        assert sorted(scheduled(checkpoints)) == files
        assert checkpoints.kv[CATCH_UP]["state"] == "done"
        assert notices(restarted, STARTED) == []
        assert len(notices(restarted, DONE)) == 1
        assert set(files) <= db.readable(BOB_EMAIL)
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        await restarted.run_sync()
        assert db.readable(BOB_EMAIL) & set(files) == set()

    async def test_each_run_keeps_to_the_history_pages_and_replay_reads_it_has(
        self, box_api, db, checkpoints, clock, monkeypatch,
    ) -> None:
        """Pages of 3 events, 2 history pages and 2 replayed reads a run: six old dated invites take three runs, none
        of which reads more, however many reconcilers it applies marks with. The owner is told once when it starts
        (with the items left) and once when it is done."""
        seed(box_api, db)
        box_api.page_cap["/2.0/events"] = 3
        ends = clock.now + timedelta(days=3)
        files = dated_files(box_api, 6, ends)
        await synced(box_api, db, checkpoints)
        connector = await upgraded(db, checkpoints)
        monkeypatch.setattr(BoxConnector, "SHARE_HISTORY_PAGES", 2)
        monkeypatch.setattr(events, "REPLAY_READS_PER_RUN", 2)

        per_run = []
        for _ in range(5):
            if checkpoints.kv.get(CATCH_UP, {}).get("state") == "done":
                break
            clock.now += timedelta(hours=1)
            since = len(box_api.requests)
            await connector.run_sync()
            read = {p.split("/")[3] for p, _ in item_reads(box_api, since)
                    if p.endswith("/collaborations") and p.split("/")[3] in files}
            per_run.append((len(history_reads(box_api, since)), len(read)))

        assert per_run == [(2, 2), (2, 2), (0, 2)]
        assert sorted(scheduled(checkpoints)) == files
        [started] = notices(connector, STARTED)
        assert started["severity"].name == "WARNING"
        assert "1 item(s) are left to read so far, and more of the history is still to come" in started["message"]
        assert "a share that ended before the update may still give access" in started["message"]
        [done] = notices(connector, DONE)
        assert done["severity"].name == "INFO"
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        await connector.run_sync()
        assert db.readable(BOB_EMAIL) & set(files) == set()

    async def test_a_run_that_reads_the_last_page_of_the_catch_up_is_whole(self, box_api, db, checkpoints, clock) -> None:
        """The replay was done before the update, so the run reads the catch-up alone."""
        seed(box_api, db)
        dated_files(box_api, 1, clock.now + timedelta(days=3))
        await synced(box_api, db, checkpoints)
        connector = await upgraded(db, checkpoints)
        clock.now += timedelta(hours=1)

        assert await platform_run(connector, db) == ("succeeded", "")

        assert checkpoints.kv[CATCH_UP]["state"] == "done"

    async def test_a_run_that_ends_the_replay_and_leaves_catch_up_pages_is_partial(
        self, box_api, db, checkpoints, clock, monkeypatch,
    ) -> None:
        monkeypatch.setattr(BoxConnector, "SHARE_HISTORY_PAGES", 2)
        seed(box_api, db)
        box_api.page_cap["/2.0/events"] = 1
        dated_files(box_api, 6, clock.now + timedelta(days=3))
        await synced(box_api, db, checkpoints)
        connector = await upgraded(db, checkpoints)

        async def replay_left() -> bool:
            return (await connector.box_cursor_sync_point.read_sync_point(connector.SHARE_HISTORY_KEY))["pending"]

        assert await replay_left()
        while await replay_left():
            clock.now += timedelta(hours=1)
            ended = await platform_run(connector, db)

        assert checkpoints.kv[CATCH_UP]["state"] == "running"
        assert ended == ("partial", MORE)

    async def test_the_catch_up_reads_only_the_history_pages_the_replay_leaves(
        self, box_api, db, checkpoints, clock, monkeypatch,
    ) -> None:
        """The update finds the share-history replay still paging: its full sync ran out of history pages (2 a run here,
        one event a page). Each run's replay reads first, and the catch-up reads what is left of the run's 2 pages,
        never more. Every old date is learned, the catch-up's from the start of the history."""
        monkeypatch.setattr(BoxConnector, "SHARE_HISTORY_PAGES", 2)
        seed(box_api, db)
        box_api.page_cap["/2.0/events"] = 1
        ends = clock.now + timedelta(days=3)
        files = dated_files(box_api, 6, ends)
        await synced(box_api, db, checkpoints)
        connector = await upgraded(db, checkpoints)

        per_run = []
        for _ in range(8):
            if checkpoints.kv.get(CATCH_UP, {}).get("state") == "done":
                break
            clock.now += timedelta(hours=1)
            since = len(box_api.requests)
            await connector.run_sync()
            per_run.append(history_reads(box_api, since))

        replay = ",".join(SHARE_HISTORY_TYPES)
        # The first run after the update is the replay's alone: it still had pages to read, and took both.
        assert [types for _, types in per_run[0]] == [replay, replay]
        assert "0" not in [position for position, _ in per_run[0]]
        assert [len(reads) for reads in per_run if len(reads) > 2] == []
        assert ("0", ",".join(EXPIRY_HISTORY_TYPES)) in [read for reads in per_run for read in reads]
        assert checkpoints.kv[CATCH_UP]["state"] == "done"
        assert sorted(scheduled(checkpoints)) == files

    async def test_a_run_that_could_not_read_everything_does_not_move_it_on(self, box_api, db, checkpoints, clock) -> None:
        """The first run after the update is a full sync (a walk is owed) that cannot list Team. Its catch-up reads the
        end-date events to their end, but a run that did not read everything moves the catch-up on no more than it
        marks its own replay done: it stays at that stage, and no end notice is sent. The next run, which reads
        everything, finishes it."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=3)
        collab = box_api.collaborate("f-proj", BOB, expires_at=ends)
        collab_event(box_api, "COLLABORATION_INVITE", "f-proj", collab, BOB)
        await synced(box_api, db, checkpoints)
        connector = await upgraded(db, checkpoints)
        # The stream position is gone, so a walk is owed; the share history keeps its own position.
        for key in [k for k in checkpoints.sync_points if k.endswith(("/event_stream_cursor", "/event_stream_cursor_v2"))]:
            del checkpoints.sync_points[key]
        box_api.fail("GET", "/2.0/folders/f-team/items", 503, times=100_000)
        clock.now += timedelta(hours=1)
        since = len(box_api.requests)

        await run(connector)

        assert connector.full_sync_coverage().complete is False
        assert ("0", ",".join(EXPIRY_HISTORY_TYPES)) in history_reads(box_api, since)
        assert checkpoints.kv[CATCH_UP]["state"] == "running"
        assert checkpoints.kv[CATCH_UP]["stage"] == "expiry"
        assert len(notices(connector, STARTED)) == 1
        assert notices(connector, DONE) == []
        box_api.faults.clear()
        clock.now += timedelta(hours=1)

        await run(connector)

        assert checkpoints.kv[CATCH_UP]["state"] == "done"
        assert len(notices(connector, DONE)) == 1
        assert scheduled(checkpoints) == {"f-proj": [[int(ends.timestamp()), "USER", BOB]]}
        assert PROJECT <= db.readable(BOB_EMAIL)
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        await run(connector)
        assert db.readable(BOB_EMAIL) & PROJECT == set()

    async def test_a_page_whose_items_could_neither_be_read_nor_kept_is_read_again(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """The catch-up reads the page that names the old share while the store refuses to keep the items to read, and
        Box cannot read the folder. The run ends partial and says that the changes to apply could not be kept, and the
        catch-up stays before that page: past it, nothing would name the share again. The next run reads the page
        again, learns the date, and the share ends on it."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=3)
        collab = box_api.collaborate("f-proj", BOB, expires_at=ends)
        collab_event(box_api, "COLLABORATION_INVITE", "f-proj", collab, BOB)
        await synced(box_api, db, checkpoints)
        connector = await upgraded(db, checkpoints)
        refuse = failing(connector.config_service, "update_config", lambda key: key == MARKS, ConnectionError("the store is down"))
        box_api.fail("GET", "/2.0/folders/f-proj", 500, times=100_000)
        clock.now += timedelta(hours=1)

        assert await run(connector) == FAULTED_RUN

        [told] = notices(connector, INCOMPLETE)
        assert "its own list of the Box changes still to apply" in told["message"]
        assert connector._read_complete is False
        assert MARKS not in checkpoints.kv and scheduled(checkpoints) == {}
        assert {k: checkpoints.kv[CATCH_UP][k] for k in ("state", "stage", "position")} == {
            "state": "running", "stage": "grants", "position": "0"}
        refuse["on"] = False
        box_api.faults.clear()
        clock.now += timedelta(hours=1)

        assert await run(connector) == ""

        assert connector._read_complete is True
        assert scheduled(checkpoints) == {"f-proj": [[int(ends.timestamp()), "USER", BOB]]}
        assert checkpoints.kv[CATCH_UP]["state"] == "done"
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        await run(connector)
        assert db.readable(BOB_EMAIL) & PROJECT == set()

    @pytest.mark.parametrize("held", ["the store cannot read it", "text", "a stage of another version"])
    async def test_a_catch_up_key_that_cannot_be_used_is_told_and_reads_no_history(
        self, box_api, db, checkpoints, clock, held,
    ) -> None:
        """How far the catch-up is cannot be known: the store cannot read its key, or the key holds a value this version
        did not write. An old dated share may then outlast its date, so no run is complete, the owner is told, and
        nothing is read or written over on a guess. Once the key can be used the history is read, and the old share
        ends on its date."""
        seed(box_api, db)
        ends = clock.now + timedelta(days=3)
        collab = box_api.collaborate("f-proj", BOB, expires_at=ends)
        collab_event(box_api, "COLLABORATION_INVITE", "f-proj", collab, BOB)
        await synced(box_api, db, checkpoints)
        connector = await upgraded(db, checkpoints)
        broken = failing(connector.config_service, "get_config", lambda key: key == CATCH_UP,
                         ConnectionError("stored value cannot be decoded"))
        broken["on"] = held == "the store cannot read it"
        value = {"text": "not a state", "a stage of another version": {"state": "running", "stage": "links", "position": "0"}}
        if held in value:
            checkpoints.kv[CATCH_UP] = value[held]
        before = dict(checkpoints.kv)
        clock.now += timedelta(hours=1)
        since = len(box_api.requests)

        assert await run(connector) == FAULTED_RUN

        assert connector._read_complete is False
        assert len(fault_notices(connector)) == 1
        assert notices(connector, STARTED) == notices(connector, DONE) == []
        assert history_reads(box_api, since) == []
        assert checkpoints.kv.get(CATCH_UP) == before.get(CATCH_UP)
        broken["on"] = False
        checkpoints.kv.pop(CATCH_UP, None)
        clock.now += timedelta(hours=1)
        await connector.run_sync()
        assert connector._read_complete is True
        assert checkpoints.kv[CATCH_UP]["state"] == "done"
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        await connector.run_sync()
        assert db.readable(BOB_EMAIL) & PROJECT == set()


class TestBoxRefusesTheCatchUp:
    """Box does not give the catch-up its pages, while the live event stream works. No other read of the run meets it, as
    an ordinary run replays no history: only the catch-up can say it."""

    async def owed(self, box_api: Any, db: Any, checkpoints: Any, ends: Any) -> BoxConnector:  # noqa: ANN401
        """An upgraded connector with Bob's share of Project, given with an end date before the update."""
        seed(box_api, db)
        collab = box_api.collaborate("f-proj", BOB, expires_at=ends)
        collab_event(box_api, "COLLABORATION_INVITE", "f-proj", collab, BOB)
        await synced(box_api, db, checkpoints)
        return await upgraded(db, checkpoints)

    @pytest.mark.parametrize("refused", [
        pytest.param({"event_type": ",".join(EXPIRY_HISTORY_TYPES)}, id="its end-date events"), pytest.param({}, id="all history"),
    ])
    async def test_each_run_names_the_scope_and_the_catch_up_goes_on_once_it_is_on(
        self, box_api, db, checkpoints, clock, refused,
    ) -> None:
        """Box answers 403. The run's notice names the scope to turn on; the run is not complete, but it does not fail:
        what it did read stands. The catch-up waits where it was, and is not called done. Once the scope is on, the
        history is read, and the old share ends on its date."""
        ends = clock.now + timedelta(days=3)
        connector = await self.owed(box_api, db, checkpoints, ends)
        box_api.fail("GET", "/2.0/events", 403, times=1000, query={"stream_type": "admin_logs", **refused},
                     code="access_denied_insufficient_permissions")
        for run_number in (1, 2):
            clock.now += timedelta(hours=1)
            since = len(box_api.requests)

            assert await run(connector) == ""

            assert ("0", ",".join(EXPIRY_HISTORY_TYPES)) in history_reads(box_api, since)
            assert connector._read_complete is False
            told = notices(connector, INCOMPLETE)
            assert len(told) == run_number
            assert "'Manage enterprise properties' scope" in told[-1]["message"]
            assert "sharing history" in told[-1]["message"]
        assert checkpoints.kv[CATCH_UP] == {"state": "running", "stage": "expiry", "position": "0", "told": True}
        assert notices(connector, DONE) == []
        box_api.faults.clear()
        clock.now += timedelta(hours=1)

        assert await run(connector) == ""

        assert connector._read_complete is True
        assert checkpoints.kv[CATCH_UP]["state"] == "done"
        assert len(notices(connector, INCOMPLETE)) == 2
        clock.now = ends + timedelta(minutes=5)
        box_api.remove_ended(clock.now)
        assert await run(connector) == ""
        assert db.readable(BOB_EMAIL) & PROJECT == set()

    async def test_a_page_box_answers_404_for_counts_towards_the_notice_of_runs_that_miss_part_of_box(
        self, box_api, db, checkpoints, clock,
    ) -> None:
        """An answer that names nothing to turn on, and that Box settles, so no run reads it again by itself. Each run
        counts as incomplete, and the last of a few in a row tells the owner so."""
        connector = await self.owed(box_api, db, checkpoints, clock.now + timedelta(days=30))
        box_api.fail("GET", "/2.0/events", 404, times=1000, query={"stream_type": "admin_logs"})
        told = []
        for _ in range(INCOMPLETE_RUNS_BEFORE_NOTICE):
            clock.now += timedelta(hours=1)
            assert await run(connector) == ""
            assert connector._read_complete is False
            told.append(len(notices(connector, "sync keeps ending without reading all of Box")))

        assert told == [0] * (INCOMPLETE_RUNS_BEFORE_NOTICE - 1) + [1]
        assert checkpoints.kv[CATCH_UP]["state"] == "running"

    async def test_a_full_sync_still_unlinks_what_box_no_longer_has(self, box_api, db, checkpoints, clock) -> None:
        """A platform full sync while the catch-up is under way. What it did not see does not depend on the history: a
        file that went from Box with no event is unlinked, and the notice names the scope."""
        connector = await self.owed(box_api, db, checkpoints, clock.now + timedelta(days=30))
        box_api.fail("GET", "/2.0/events", 403, times=1000,
                     query={"stream_type": "admin_logs", "event_type": ",".join(EXPIRY_HISTORY_TYPES)},
                     code="access_denied_insufficient_permissions")
        clock.now += timedelta(hours=1)
        assert await run(connector) == ""
        assert checkpoints.kv[CATCH_UP]["state"] == "running"
        box_api.trash("doc-top")
        assert "doc-top" in db.readable(ALICE_EMAIL)
        connector.notify.reset_mock()
        since = len(box_api.requests)

        await platform_full_sync(connector, checkpoints, db)

        assert ("0", ",".join(EXPIRY_HISTORY_TYPES)) in history_reads(box_api, since)
        assert "doc-top" not in db.readable(ALICE_EMAIL)
        [told] = notices(connector, INCOMPLETE)
        assert "'Manage enterprise properties' scope" in told["message"]
