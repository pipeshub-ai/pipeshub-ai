"""The governor inside the Box connector: the monthly bulk call cap, its counters in KV, its notices, and what a run does
when the cap stops it.

The connector runs against the fake Box and fake stores, with the governor on the conftest's virtual clock. The cap is
set through the connector's sync settings, as an admin sets it.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any
from unittest.mock import AsyncMock

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    FakeConfigService,
    VirtualClock,
    ccg_config,
    ready_connector,
)
from box_walk_worlds import add, mail, platform_full_sync
from fastapi import HTTPException

from app.config.constants.arangodb import ProgressStatus
from app.connectors.core.base.connector.stream_purpose import streaming_for_indexing
from app.connectors.core.sync import sync_runner
from app.connectors.sources.box import connector as box_connector
from app.connectors.sources.box.connector import (
    BULK_CAP_ITEM,
    BoxConnector,
    gave_up_on_rate_limit,
)
from app.connectors.sources.box.governor import CallClass, RateGovernor
from app.connectors.sources.box.state import WALK_INCOMPLETE
from app.utils.user_errors import rate_limited_gave_up

ANN, BOB = "u-ann", "u-bob"
# The reindex test: a per-PR run reads 2,000 records; the gate run sets BOX_REINDEX_RECORDS=10000.
REINDEX_RECORDS = int(os.environ.get("BOX_REINDEX_RECORDS", "2000"))


@pytest.fixture(autouse=True)
def no_full_sync_retry_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())


def world(api: FakeBoxApi, db: FakeBoxRecordsDb, folders: int = 6, files: int = 5) -> None:
    """Ann owns ``folders`` folders of ``files`` files; Bob collaborates on the first folder and on file f-0-0."""
    add(api, db, ANN)
    add(api, db, BOB)
    for f in range(folders):
        api.add_folder(f"fold-{f}", f"Folder {f}", ANN)
        for n in range(files):
            api.add_file(f"f-{f}-{n}", f"{f}-{n}.txt", ANN, parent=f"fold-{f}")
    api.collaborate("fold-0", BOB)


def with_cap(cap: int | None = None, **sync: object) -> dict[str, Any]:
    config = ccg_config()
    config["sync"] = {**({"monthlyBulkCallCap": str(cap)} if cap is not None else {}), **sync}
    return config


def set_cap(connector: BoxConnector, cap: int) -> None:
    """An admin changes the cap: the next run reads it."""
    connector.config_service.config.setdefault("sync", {})["monthlyBulkCallCap"] = str(cap)


async def connector_with(db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, config: dict[str, Any] | None = None,
                         config_service: FakeConfigService | None = None) -> BoxConnector:
    connector = await ready_connector(db, checkpoints, config, config_service=config_service)
    connector.notify = AsyncMock()
    return connector


def another_process(config: FakeConfigService) -> FakeConfigService:
    """The same store, seen from another process: its own config service, so its own governor and its own key."""
    return FakeConfigService(CONNECTOR_ID, config.config, config.kv, config.budget)


async def capped_after_sync(box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore) -> BoxConnector:
    """Everything synced, then the cap set to what is spent: no bulk call is left this month."""
    connector = await connector_with(db, checkpoints)
    await connector.run_sync()
    set_cap(connector, connector.governor.bulk_used())
    await connector.run_sync()
    assert connector.governor.bulk_allowed() is False
    return connector


def bulk_calls(api: FakeBoxApi, since: int = 0) -> int:
    """The walk's calls Box saw: listings and collaborator reads."""
    return len([r for r in api.requests[since:]
                if r.path.endswith("/items") or r.path.endswith("/collaborations")])


def bob_reads(db: FakeBoxRecordsDb, external_id: str) -> bool:
    return external_id in db.readable(mail(BOB))


class TestTheCapEndsTheWalk:
    async def test_the_walk_ends_at_the_cap_and_the_run_is_incomplete(self, box_api, db, checkpoints) -> None:
        """The cap stops the walk part way. The run reports itself incomplete, the walk is owed
        (``walk-incomplete``) with the roots it finished kept, and no bulk call is made past the cap."""
        world(box_api, db)
        connector = await connector_with(db, checkpoints, with_cap(12))

        graph = await platform_full_sync(connector, checkpoints, db)

        governor = connector.governor
        assert governor is not None and governor.bulk_allowed() is False
        assert governor.bulk_used() <= 12
        # The walk stops before its next bulk call (it asks ``budget()``): no call is refused and no read fails, so the
        # roots it finished are kept as finished.
        assert governor.snapshot()["refused"].get("budget_exhausted", 0) == 0
        assert connector._read_complete is True
        assert connector.full_sync_coverage().complete is False
        assert graph.unlink_nodes_missed_by_full_sync.await_count == 0
        owed = checkpoints.sync_points.get(f"{CONNECTOR_ID}/event_stream_cursor_v2") or next(
            v for k, v in checkpoints.sync_points.items() if k.endswith("event_stream_cursor_v2"))
        assert owed["reasons"] == [WALK_INCOMPLETE]
        assert any(item.code == BULK_CAP_ITEM for item in connector.last_action_items)

    async def test_the_walk_resumes_when_the_cap_is_raised_and_then_settles(self, box_api, db, checkpoints) -> None:
        world(box_api, db)
        connector = await connector_with(db, checkpoints, with_cap(12))
        await connector.run_sync()
        assert connector.full_sync_coverage().complete is False
        set_cap(connector, 40_000)

        await connector.run_sync()

        assert connector.governor.bulk_allowed() is True
        assert all(f"f-{f}-{n}" in db.records for f in range(6) for n in range(5))
        assert bob_reads(db, "f-0-1")
        assert checkpoints.cursor() is not None
        assert not any(item.code == BULK_CAP_ITEM for item in connector.last_action_items)

    async def test_capped_platform_full_run_incomplete(self, box_api, db, checkpoints) -> None:
        """A platform full run the cap stops, and the one resumed from its checkpoint, both report
        complete=False: a file deleted in Box with no event is not unlinked by either, and the sweep counts nothing."""
        world(box_api, db)
        connector = await connector_with(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        assert "f-5-4" in db.records
        box_api.items.pop("f-5-4")
        set_cap(connector, connector.governor.bulk_used() + 10)

        stopped = await platform_full_sync(connector, checkpoints, db)
        complete_when_stopped = connector.full_sync_coverage().complete
        set_cap(connector, 40_000)
        resumed = await platform_full_sync(connector, checkpoints, db)

        assert complete_when_stopped is False and connector.full_sync_coverage().complete is False
        assert stopped.unlink_nodes_missed_by_full_sync.await_count == 0
        assert resumed.unlink_nodes_missed_by_full_sync.await_count == 0
        assert "f-5-4" in db.records
        assert not [k for k in checkpoints.sync_points if k.endswith("sweep_asks")
                    and '"f-5-4"' in str(checkpoints.sync_points[k])]

    async def test_after_the_cap_stops_a_walk_the_next_run_still_applies_a_revocation(self, box_api, db, checkpoints) -> None:
        """The cap stops a walk mid-way. Bob's share of a file is then removed in Box. The next scheduled
        run, with the walk still owed and no bulk call left, takes his access away: the user and group lists and the
        share history are INCREMENTAL, which the cap never stops."""
        world(box_api, db)
        box_api.add_file("f-shared", "shared.txt", ANN)
        collab = box_api.collaborate("f-shared", BOB)
        connector = await connector_with(db, checkpoints)
        await connector.run_sync()
        assert bob_reads(db, "f-shared")
        box_api.add_folder("fold-new", "New", ANN)
        for n in range(30):
            box_api.add_file(f"f-new-{n}", f"new-{n}.txt", ANN, parent="fold-new")
        set_cap(connector, connector.governor.bulk_used() + 5)
        await platform_full_sync(connector, checkpoints, db)
        assert connector.governor.bulk_allowed() is False
        box_api.collaborations["f-shared"].clear()
        box_api.add_event("COLLABORATION_REMOVE", {
            "type": "collaboration", "id": collab, "item": {"type": "file", "id": "f-shared"},
            "accessible_by": {"type": "user", "id": BOB, "login": mail(BOB)},
        }, created_by={"type": "user", "id": ANN, "login": mail(ANN)})
        bulk_before = connector.governor.bulk_used()

        await connector.run_sync()

        assert not bob_reads(db, "f-shared")
        assert bob_reads(db, "f-0-1")
        assert connector.governor.bulk_used() == bulk_before
        assert connector.full_sync_coverage().complete is False


class TestIndexFetches:
    async def test_index_fetch_fails_fast_at_cap(self, box_api, db, checkpoints) -> None:
        """At the cap an index fetch answers 429 with Retry-After 3600, without a call to Box, which the
        platform's deferral honours; a person's preview of the same file still opens."""
        world(box_api, db, folders=1, files=2)
        connector = await capped_after_sync(box_api, db, checkpoints)
        record = db.records["f-0-0"]
        asked = len(box_api.calls("GET", "/2.0/files/f-0-0/content"))

        with streaming_for_indexing(), pytest.raises(HTTPException) as held:
            await connector.get_signed_url(record)
        preview = await connector.get_signed_url(record)

        assert (held.value.status_code, held.value.headers["Retry-After"]) == (429, "3600")
        assert preview.endswith("/d/f-0-0")
        assert len(box_api.calls("GET", "/2.0/files/f-0-0/content")) == asked + 1

    async def test_records_the_deferral_failed_during_the_cap_are_queued_again(self, box_api, db, checkpoints) -> None:
        """The cap lasts more than a day, so indexing failed the records whose fetches it held back. When the
        cap is raised, the next run queues each of them again (their fetches then go as BULK_INDEX), only them, and
        only once."""
        world(box_api, db, folders=1, files=4)
        connector = await capped_after_sync(box_api, db, checkpoints)
        with streaming_for_indexing(), pytest.raises(HTTPException):
            await connector.get_signed_url(db.records["f-0-0"])
        await connector.governor.flush()
        held = [db.records[i] for i in ("f-0-0", "f-0-1", "f-0-2")]
        other = db.records["f-0-3"]
        for record in held:
            record.indexing_status = ProgressStatus.FAILED.value
            record.reason = rate_limited_gave_up("Box", 1_800_000_000_000, 1_799_000_000_000, 24)
        other.indexing_status, other.reason = ProgressStatus.FAILED.value, "This file is not a supported type."
        asked: list[tuple[str, Any]] = []

        async def failed(connector_id: str, status_filters: list[str], limit: int | None = None, offset: int = 0,
                         after_key: str | None = None, **_: Any) -> list[Any]:  # noqa: ANN401
            asked.append((connector_id, status_filters))
            rows = sorted((r for r in db.records.values() if r.indexing_status in status_filters), key=lambda r: r.id)
            rows = [r for r in rows if after_key is None or r.id > after_key]
            return rows[:limit]

        db.get_records_by_status = failed
        await connector.run_sync()
        assert db.reindexed == []
        set_cap(connector, 40_000)

        await connector.run_sync()
        await connector.run_sync()

        assert sorted(r.external_record_id for r in db.reindexed) == ["f-0-0", "f-0-1", "f-0-2"]
        assert asked and all(f == [ProgressStatus.FAILED.value] for _, f in asked)

    def test_the_words_indexing_gives_up_with_are_the_ones_the_connector_looks_for(self) -> None:
        assert gave_up_on_rate_limit(rate_limited_gave_up("Box", 1_800_000_000_000, 1_799_000_000_000, 24))
        assert gave_up_on_rate_limit(rate_limited_gave_up(None, 1_800_000_000_000, 1_799_000_000_000, 24))
        assert not gave_up_on_rate_limit("This file is not a supported type.") and not gave_up_on_rate_limit(None)


class TestCounters:
    async def test_counters_persist(self, box_api, db, checkpoints, monkeypatch, governor_clock: VirtualClock) -> None:
        """A run's counts are written to KV under this process's key. A restarted process (a new key)
        continues from what the first wrote, give or take the calls made since its last write; a new month starts
        from nothing."""
        world(box_api, db, folders=2, files=3)
        config = FakeConfigService(CONNECTOR_ID, ccg_config(), checkpoints.kv)
        monkeypatch.setattr(box_connector, "process_identity", lambda: "host-1-sync-exec-0-p100")
        first = await connector_with(db, checkpoints, config_service=config)
        rebuilt = await connector_with(db, checkpoints, config_service=config)
        await first.run_sync()
        written = first.governor.bulk_used()
        await first.reindex_records([db.records["f-0-0"], db.records["f-0-1"]])
        killed_with = first.governor.bulk_used()
        keys = sorted(config.budget)
        monkeypatch.setattr(box_connector, "process_identity", lambda: "host-1-sync-exec-0-p200")

        second = await connector_with(db, checkpoints, config_service=another_process(config))
        await second.governor.refresh()

        # A connector built again in the same process keeps the same governor: one rate, one count.
        assert rebuilt.governor is first.governor
        assert written > 0 and killed_with == written + 2
        assert keys == [f"/services/connectors/{CONNECTOR_ID}/box/budget/{first.governor._month.month}/host-1-sync-exec-0-p100"]
        assert second.governor.bulk_used() == written
        assert config.budget[keys[0]]["byClass"][CallClass.BULK.value] >= 1
        assert config.budget[keys[0]]["byClass"][CallClass.INCREMENTAL.value] >= 1

        governor_clock.started = governor_clock.utc_now().replace(day=28) + (governor_clock.utc_now().replace(day=28)
                                                                           - governor_clock.utc_now().replace(day=1))
        await second.run_sync()
        assert second.governor._month.month != first.governor._month.month
        assert second.governor.bulk_used() == second.governor._month.bulk

    async def test_counters_survive_prep(self, box_api, db, checkpoints) -> None:
        """A platform full run's preparation deletes the sync points; the counters are in KV, so they
        continue, and the cap still holds for the run that follows."""
        world(box_api, db)
        config = FakeConfigService(CONNECTOR_ID, ccg_config(), checkpoints.kv)
        connector = await connector_with(db, checkpoints, config_service=config)
        await connector.run_sync()
        used = connector.governor.bulk_used()
        set_cap(connector, used + 5)
        fresh = await connector_with(db, checkpoints, config_service=config)

        await platform_full_sync(fresh, checkpoints, db)

        assert fresh.governor.bulk_used() >= used
        assert fresh.governor.bulk_used() <= used + 5
        assert fresh.full_sync_coverage().complete is False
        assert not [k for k in checkpoints.sync_points if "budget" in k]

    async def test_token_requests_count(self, box_api, db, checkpoints) -> None:
        """Box counts token requests against the allowance, so the governor does too."""
        world(box_api, db, folders=1, files=1)
        connector = await connector_with(db, checkpoints)
        await connector.run_sync()

        snap = connector.governor.snapshot()
        assert snap["token_requests"] == len(box_api.calls("POST", "/oauth2/token")) >= 1


class TestNotices:
    async def test_monthly_notices(self, box_api, db, checkpoints) -> None:
        """``monthlyTotalCallNotice`` and the bulk cap each send a notice at 80 % and at 100 %, once each, across
        runs and across processes sharing the store."""
        world(box_api, db)
        config = FakeConfigService(CONNECTOR_ID, with_cap(40, monthlyTotalCallNotice="45"), checkpoints.kv)
        connectors = [await connector_with(db, checkpoints, config_service=c) for c in (config, another_process(config))]
        for _ in range(3):
            for connector in connectors:
                checkpoints.sync_points.clear()
                await connector.run_sync()

        for connector in connectors:
            await connector.governor.refresh()
        assert connectors[0].governor.total_used() >= 45 and connectors[0].governor.bulk_used() >= 40
        titles = [call.kwargs["title"] for c in connectors for call in c.notify.await_args_list]
        assert sorted(titles) == sorted([
            "Box: 80% of the monthly bulk call cap used", "Box: monthly bulk call cap reached",
            "Box: 80% of the monthly Box call allowance used", "Box: 100% of the monthly Box call allowance used",
        ])


class TestClasses:
    async def test_narrowing_work_is_incremental(self, box_api, db, checkpoints, monkeypatch) -> None:
        """In a full sync, the walk's calls are BULK; the user and group lists, the event-stream reads
        and the sweep's asks are INCREMENTAL, so the cap never stops them."""
        world(box_api, db, folders=2, files=2)
        connector = await connector_with(db, checkpoints)
        await connector.run_sync()
        box_api.items.pop("f-1-1")
        classes: dict[str, set[str]] = {}
        run = RateGovernor.run

        async def spy(self: RateGovernor, identity: Any, cls: Any, fn: Any, *, route: str = "", **kw: Any) -> Any:  # noqa: ANN401
            from app.connectors.sources.box.governor import current_call_class

            classes.setdefault(route, set()).add((cls or current_call_class(self.default_class)).value)
            return await run(self, identity, cls, fn, route=route, **kw)

        monkeypatch.setattr(RateGovernor, "run", spy)
        await platform_full_sync(connector, checkpoints, db)

        assert classes["folders_get_folder_items"] == {"bulk"}
        assert classes["users_get_users"] == {"incremental"}
        assert classes["groups_get_groups"] == {"incremental"}
        assert classes["events_get_events"] == {"incremental"}
        # The sweep asks about f-1-1, which no walk reached.
        assert "incremental" in classes["files_get_file_by_id"]

    async def test_a_reindex_is_bulk_and_there_is_no_cap_by_default(self, box_api, db, checkpoints) -> None:
        world(box_api, db, folders=1, files=2)
        connector = await connector_with(db, checkpoints)
        await connector.run_sync()
        before = connector.governor.snapshot()["by_class"].get("bulk", 0)

        await connector.reindex_records([db.records["f-0-0"], db.records["f-0-1"]])

        assert connector.governor.snapshot()["by_class"]["bulk"] == before + 2
        assert connector.governor._cap is None

    async def test_in_process_the_connector_takes_the_whole_rate(self, box_api, db, checkpoints) -> None:
        """In-process mode, one connector worker: the whole per-identity rate."""
        connector = await connector_with(db, checkpoints)
        assert connector.governor.per_identity_rate == 600.0

    async def test_reindex_bounded(self, box_api, db, checkpoints) -> None:
        """A reindex of one owner's records never has more than ``maxConcurrency`` calls at Box at once,
        and reads every record."""
        add(box_api, db, ANN)
        for n in range(REINDEX_RECORDS):
            box_api.add_file(f"r-{n}", f"r-{n}.txt", ANN)
        connector = await connector_with(db, checkpoints)
        await connector.run_sync()
        records = [db.records[f"r-{n}"] for n in range(REINDEX_RECORDS)]
        box_api.peak_in_flight = 0
        start = len(box_api.requests)

        await connector.reindex_records(records)

        reads = [r for r in box_api.requests[start:] if re.fullmatch(r"/2\.0/files/r-\d+", r.path)]
        assert len(reads) == REINDEX_RECORDS
        assert box_api.peak_in_flight <= connector.governor.max_concurrency == 8
        logging.getLogger("test.box").info("box.reindex.bounded", extra={"records": len(reads),
                                                                        "peak_in_flight": box_api.peak_in_flight})


class TestTheBreakerEndsTheWalk:
    async def test_an_open_breaker_leaves_the_platform_full_run_incomplete(self, box_api, db, checkpoints) -> None:
        """Box fails most of Ann's calls (503) for long enough to open her breaker: her bulk calls are then refused
        without a call to Box, the platform full run reports itself incomplete, nothing is unlinked (a file deleted in
        Box with no event stays), and the sweep counts nothing."""
        world(box_api, db, folders=6, files=8)
        connector = await connector_with(db, checkpoints)
        await platform_full_sync(connector, checkpoints, db)
        box_api.items.pop("f-5-7")
        for f in range(6):
            for n in range(8):
                box_api.fail("GET", f"/2.0/files/f-{f}-{n}/collaborations", 503, times=10_000, as_user=ANN)
        sent_before = len(box_api.requests)

        graph = await platform_full_sync(connector, checkpoints, db)

        lane = connector.governor.snapshot()["lanes"][ANN]
        reads = [r for r in box_api.requests[sent_before:] if r.path.endswith("/collaborations") and r.as_user == ANN]
        assert lane["breaker"] == "open"
        assert connector.governor.snapshot()["refused"].get("breaker_open", 0) >= 1
        # Each of the 48 reads would have been tried four times; the breaker cut that short.
        assert len(reads) < 48 * 4
        assert connector.full_sync_coverage().complete is False
        assert graph.unlink_nodes_missed_by_full_sync.await_count == 0
        assert "f-5-7" in db.records
        assert not [k for k in checkpoints.sync_points if k.endswith("sweep_asks")]
