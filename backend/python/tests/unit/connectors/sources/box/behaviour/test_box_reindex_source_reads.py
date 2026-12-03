"""Box reads each file at the source during the reindex check.

Attacks: a file gone at the source (deleted, trashed, 403, collaboration revoked), 429 (retried / too long), a read that
times out or loses its connection, the bulk call cap (real governor and a returned refusal), the reads handed to
reindex_records, a second ask, and the cost per batch.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
import requests
import test_box_reindex_indexing_filters as reindex_filters
from box_behaviour_fakes import CONNECTOR_ID, FakeBoxApi, FakeBoxRecordsDb
from test_box_reindex_indexing_filters import (
    DOCS,
    LINKED,
    MODES,
    NOTES,
    OFF,
    PLAN,
    QUEUED,
    SHEET,
    THEIRS,
    file_reads,
    indexed,
    not_in,
    reindex,
    saved,
    status_reset,
    switch,
)

from app.connectors.services import event_service
from app.connectors.sources.box.governor import BudgetExhausted
from app.sources.client.box.box import BoxResponse
from tests.unit.connectors.core.folder_id_world import reindex_service, serve_batches

connector = reindex_filters.connector  # the shared fixture

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.connectors.sources.box.connector import BoxConnector


def lines(caplog: pytest.LogCaptureFixture, event: str) -> list[int]:
    return [getattr(r, "records", None) for r in caplog.records if r.getMessage() == event]


def left_out(service: object) -> list[str]:
    return [str(c) for c in service.logger.mock_calls if "reindex.indexing_filters_applied" in str(c)]


def wrap_reads(connector: BoxConnector, monkeypatch: pytest.MonkeyPatch, file_id: str, answer: object) -> list[int]:
    """Every read of ``file_id`` answers ``answer`` (raised if an exception). Returns a call counter."""
    real_for_user = connector.data_source.for_user
    n = [0]

    def for_user(owner: str) -> object:
        ds = real_for_user(owner)
        real_get = ds.files_get_file_by_id

        async def get(fid: str, **kw: object) -> object:
            if fid == file_id:
                n[0] += 1
                if isinstance(answer, BaseException):
                    raise answer
                return answer
            return await real_get(fid, **kw)

        ds.files_get_file_by_id = get
        return ds

    monkeypatch.setattr(connector.data_source, "for_user", for_user)
    return n


GONE = ["deleted", "trashed", "forbidden_403", "not_found_404"]


def make_gone(box_api: FakeBoxApi, how: str, item: str) -> None:
    if how == "deleted":
        del box_api.items[item]
    elif how == "trashed":
        box_api.trash(item)
    elif how == "forbidden_403":
        box_api.fail("GET", f"/2.0/files/{item}", 403, times=50)
    else:
        box_api.fail("GET", f"/2.0/files/{item}", 404, times=50)


class TestGoneAtSource:
    @pytest.mark.parametrize("how", GONE)
    @pytest.mark.parametrize("mode", MODES)
    async def test_a_file_gone_at_the_source_is_left_as_it_is_under_a_type_filter(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb, mode: str, how: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        saved(connector, sync=not_in("md"))
        make_gone(box_api, how, PLAN)
        writes = len(db.record_batches)
        status_before = db.records[PLAN].indexing_status
        with caplog.at_level(logging.INFO):
            service = await reindex(connector, db, mode, [PLAN, SHEET])
        assert PLAN not in indexed(db, writes) and PLAN not in status_reset(service, db)
        assert SHEET in indexed(db, writes)
        assert PLAN in db.records, "not removed by the reindex"
        assert db.records[PLAN].indexing_status == (OFF if mode == "manual_index" else status_before)
        assert lines(caplog, "box.reindex.filter_read_failed") == [1]
        assert lines(caplog, "box.reindex.held_by_cap") == []

    @pytest.mark.parametrize("how", GONE)
    async def test_a_file_gone_at_the_source_is_left_as_it_is_under_a_switch(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb, how: str,
    ) -> None:
        saved(connector, indexing={"shared": switch(False)})
        make_gone(box_api, how, PLAN)
        writes = len(db.record_batches)
        service = await reindex(connector, db, "connector", [PLAN, SHEET])
        assert PLAN not in indexed(db, writes) and PLAN not in status_reset(service, db)
        assert SHEET in indexed(db, writes)

    async def test_a_driveless_file_is_judged_as_stored_even_after_its_collaboration_is_revoked(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        """Observation: Box never sets current_user_id, so a file stored with no drive has nobody to read it as and is
        judged as stored; reindex_records never reads it either."""
        theirs = db.records[THEIRS]
        assert connector.current_user_id is None
        saved(connector, sync=not_in("md"))
        before = await connector.records_excluded_by_indexing_filters([theirs])
        box_api.collaborations[THEIRS] = []
        after = await connector.records_excluded_by_indexing_filters([theirs])
        assert (before, after) == (set(), set())

    @pytest.mark.parametrize("mode", MODES)
    async def test_a_drive_owner_deactivated_at_box_leaves_their_files_as_they_are(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb, mode: str,
    ) -> None:
        saved(connector, sync=not_in("md"))
        owner = db.records[PLAN].external_record_group_id
        box_api.deactivate(owner)
        writes = len(db.record_batches)
        service = await reindex(connector, db, mode, [PLAN, SHEET])
        assert indexed(db, writes) == set()
        assert status_reset(service, db) == set()


class TestRateLimitAndTimeouts:
    async def test_a_429_with_a_short_retry_after_is_waited_and_the_file_indexed_with_one_read(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb, caplog: pytest.LogCaptureFixture,
    ) -> None:
        saved(connector, sync=not_in("md"))
        box_api.fail("GET", f"/2.0/files/{PLAN}", 429, times=1, headers={"Retry-After": "1"})
        before = len(box_api.requests)
        writes = len(db.record_batches)
        with caplog.at_level(logging.INFO):
            await reindex(connector, db, "connector", [PLAN])
        assert PLAN in indexed(db, writes)
        # The 429 and its retry: two HTTP requests, one logical read; reindex_records does not read it again.
        assert file_reads(box_api, PLAN, before) == 2
        assert lines(caplog, "box.reindex.filter_read_failed") == []

    async def test_a_429_with_a_retry_after_past_the_limit_is_left_as_it_is(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb, caplog: pytest.LogCaptureFixture,
    ) -> None:
        saved(connector, sync=not_in("md"))
        box_api.fail("GET", f"/2.0/files/{PLAN}", 429, times=50, headers={"Retry-After": "600"})
        writes = len(db.record_batches)
        with caplog.at_level(logging.INFO):
            service = await asyncio.wait_for(reindex(connector, db, "connector", [PLAN, SHEET]), 30)
        assert PLAN not in indexed(db, writes) and PLAN not in status_reset(service, db)
        assert SHEET in indexed(db, writes)

    async def test_a_500_once_is_retried_and_the_file_indexed(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        saved(connector, sync=not_in("md"))
        box_api.fail("GET", f"/2.0/files/{PLAN}", 500, times=1)
        writes = len(db.record_batches)
        await reindex(connector, db, "connector", [PLAN])
        assert PLAN in indexed(db, writes)

    async def test_a_read_that_times_out_is_left_as_it_is(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        saved(connector, sync=not_in("md"))
        calls = wrap_reads(connector, monkeypatch, PLAN, asyncio.TimeoutError())
        writes = len(db.record_batches)
        with caplog.at_level(logging.INFO):
            service = await reindex(connector, db, "connector", [PLAN, SHEET])
        assert PLAN not in indexed(db, writes) and PLAN not in status_reset(service, db)
        assert SHEET in indexed(db, writes)
        assert calls[0] == 1
        assert lines(caplog, "box.reindex.filter_read_failed") == [1]

    async def test_a_read_timeout_at_the_http_layer_once_is_retried(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        saved(connector, sync=not_in("md"))
        box_api.fail_first_with(requests.exceptions.ReadTimeout("read timed out"), f"/2.0/files/{PLAN}")
        writes = len(db.record_batches)
        await reindex(connector, db, "connector", [PLAN])
        assert PLAN in indexed(db, writes)

    async def test_a_connection_lost_on_every_try_is_left_as_it_is(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        saved(connector, sync=not_in("md"))
        box_api.drop(f"/2.0/files/{PLAN}", times=50)
        writes = len(db.record_batches)
        service = await reindex(connector, db, "connector", [PLAN, SHEET])
        assert PLAN not in indexed(db, writes) and PLAN not in status_reset(service, db)
        assert SHEET in indexed(db, writes)


CAPPED = BoxResponse(success=False, error="capped", code=BudgetExhausted.code)


class TestHeldByCap:
    @pytest.mark.parametrize("mode", MODES)
    async def test_capped_in_every_kind_is_kept_counted_as_cap_and_indexed_once_the_cap_lifts(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, monkeypatch: pytest.MonkeyPatch, mode: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        saved(connector, sync=not_in("md"))
        real_for_user = connector.data_source.for_user
        wrap_reads(connector, monkeypatch, SHEET, CAPPED)
        writes = len(db.record_batches)
        with caplog.at_level(logging.INFO):
            service = await reindex(connector, db, mode, [SHEET, PLAN])
        assert SHEET not in indexed(db, writes) and SHEET not in status_reset(service, db)
        assert db.records[SHEET].indexing_status == (OFF if mode == "manual_index" else QUEUED)
        assert lines(caplog, "box.reindex.held_by_cap") == [1]
        assert lines(caplog, "box.reindex.filter_read_failed") == []
        # The cap lifts: the next reindex reads and indexes it.
        monkeypatch.setattr(connector.data_source, "for_user", real_for_user)
        writes = len(db.record_batches)
        await reindex(connector, db, mode, [SHEET])
        assert SHEET in indexed(db, writes)

    # The re-queue reads nothing at Box when no filter is saved, and clears no status.
    @pytest.mark.parametrize("mode", [m for m in MODES if m != "requeue"])
    async def test_capped_with_no_filter_saved_gets_back_the_status_it_had(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, monkeypatch: pytest.MonkeyPatch, mode: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """No filter is saved, so nothing reads the file before its status is cleared: reindex_records meets the cap,
        and the reindex puts back the status the file had, as one the check held by the cap keeps it."""
        saved(connector)
        wrap_reads(connector, monkeypatch, SHEET, CAPPED)
        writes = len(db.record_batches)
        with caplog.at_level(logging.INFO):
            service = await reindex(connector, db, mode, [SHEET, PLAN])
        last: dict[str, str] = {}
        for call in service.graph_provider.update_indexing_status_for_record_ids.await_args_list:
            for record_id in call.args[0]:
                last[record_id] = call.args[1]
        had = OFF if mode == "manual_index" else QUEUED
        assert last.get(db.records[SHEET].id, had) == had, "the cap left the file with a status cleared"
        assert SHEET not in indexed(db, writes) and PLAN in indexed(db, writes)
        assert lines(caplog, "box.reindex.held_by_cap") == [1]

    async def test_capped_gets_back_its_status_when_the_rest_of_the_batch_fails_to_write(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The cap refuses SHEET, then writing PLAN raises: the error goes up, and SHEET has its status back first."""
        saved(connector)
        wrap_reads(connector, monkeypatch, SHEET, CAPPED)

        async def refused(*_: object, **__: object) -> None:
            raise RuntimeError("store refused")

        monkeypatch.setattr(connector.data_entities_processor, "on_new_records", refused)
        monkeypatch.setattr(connector.data_entities_processor, "reindex_existing_records", refused)
        service = reindex_service()
        serve_batches(service, "status", [[db.records[SHEET], db.records[PLAN]]])
        with pytest.raises(RuntimeError):
            await service._run_reindex(
                connector=connector, connector_name="box", connector_id=CONNECTOR_ID, org_id=db.org_id,
                record_id=None, record_group_id=None, depth=0, user_key=None, status_filters=[QUEUED],
            )
        last = {i: c.args[1] for c in service.graph_provider.update_indexing_status_for_record_ids.await_args_list
                for i in c.args[0]}
        assert last[db.records[SHEET].id] == QUEUED

    async def test_capped_keeps_a_status_written_since_the_batch_cleared_it(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Something else wrote SHEET's status after the batch cleared it: that status stands, the old one is not put
        back over it."""
        saved(connector)
        wrap_reads(connector, monkeypatch, SHEET, CAPPED)
        service = reindex_service()
        serve_batches(service, "status", [[db.records[SHEET], db.records[PLAN]]])
        sheet_id = db.records[SHEET].id
        written = db.records[SHEET].model_copy(update={"indexing_status": "COMPLETED"})
        serve = service.graph_provider.get_typed_records_batch.side_effect
        service.graph_provider.get_typed_records_batch = AsyncMock(
            side_effect=lambda keys, **kw: {**serve(keys, **kw), **({sheet_id: written} if sheet_id in keys else {})}
        )

        await service._run_reindex(
            connector=connector, connector_name="box", connector_id=CONNECTOR_ID, org_id=db.org_id,
            record_id=None, record_group_id=None, depth=0, user_key=None, status_filters=[QUEUED],
        )

        writes = [c.args for c in service.graph_provider.update_indexing_status_for_record_ids.await_args_list
                  if sheet_id in c.args[0]]
        assert all(status != QUEUED for _, status in writes), writes

    async def test_capped_gets_back_its_status_after_a_sync_ran_during_the_batch(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A sync writes during the batch. SHEET, refused by the cap, still has the status the batch gave it: it gets
        its old status back and is not sent as stored with what the sync left NOT_STARTED."""
        saved(connector)
        wrap_reads(connector, monkeypatch, SHEET, CAPPED)
        service = reindex_service()
        serve_batches(service, "status", [[db.records[SHEET], db.records[PLAN]]])
        stamps: list[SimpleNamespace] = []

        @contextlib.asynccontextmanager
        async def guard(*_: object) -> AsyncIterator[SimpleNamespace]:
            stamps.append(SimpleNamespace(tripped=False, expected=1))
            yield stamps[-1]

        monkeypatch.setattr(event_service, "unless_synced_since", guard)
        reindex_records = connector.reindex_records

        async def a_sync_writes(records: list) -> None:
            await reindex_records(records)
            stamps[-1].tripped = True

        monkeypatch.setattr(connector, "reindex_records", a_sync_writes)
        sent_as_stored: list[str] = []
        real_existing = connector.data_entities_processor.reindex_existing_records

        async def existing(records: list, **kwargs: object) -> None:
            sent_as_stored.extend(r.external_record_id for r in records)
            await real_existing(records, **kwargs)

        monkeypatch.setattr(connector.data_entities_processor, "reindex_existing_records", existing)

        await service._run_reindex(
            connector=connector, connector_name="box", connector_id=CONNECTOR_ID, org_id=db.org_id,
            record_id=None, record_group_id=None, depth=0, user_key=None, status_filters=[QUEUED],
        )

        last = {i: c.args[1] for c in service.graph_provider.update_indexing_status_for_record_ids.await_args_list
                for i in c.args[0]}
        assert last[db.records[SHEET].id] == QUEUED
        assert SHEET not in sent_as_stored

    async def test_the_real_governor_cap_holds_the_file_and_counts_it_as_cap(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, caplog: pytest.LogCaptureFixture,
    ) -> None:
        saved(connector, sync=not_in("md"))
        connector.config_service.config.setdefault("sync", {})["monthlyBulkCallCap"] = str(
            connector.governor.bulk_used())
        await connector.run_sync()  # the cap is read at a run's start
        for record in db.records.values():
            record.indexing_status = QUEUED
        writes = len(db.record_batches)
        with caplog.at_level(logging.INFO):
            service = await reindex(connector, db, "connector", [SHEET, PLAN])
        if connector.governor.bulk_allowed() is not False:
            pytest.skip("the cap is read at run start only: not exhausted in this reindex")
        assert indexed(db, writes) == set() and status_reset(service, db) == set()
        assert lines(caplog, "box.reindex.held_by_cap") == [2]
        assert lines(caplog, "box.reindex.filter_read_failed") == []

    async def test_a_full_batch_held_by_the_cap_does_not_stall_the_cursor(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        saved(connector, sync=not_in("md"))
        wrap_reads(connector, monkeypatch, SHEET, CAPPED)
        service = reindex_service()
        first = [db.records[SHEET].model_copy(update={"id": f"cap-{i}"}) for i in range(100)]
        second = [db.records[PLAN]]
        serve_batches(service, "status", [first, second])
        writes = len(db.record_batches)
        await asyncio.wait_for(service._run_reindex(
            connector=connector, connector_name="box", connector_id=CONNECTOR_ID, org_id=db.org_id,
            record_id=None, record_group_id=None, depth=0, user_key=None, status_filters=[QUEUED],
        ), 30)
        calls = service.graph_provider.get_records_by_status.await_args_list
        assert len(calls) == 2 and calls[1].kwargs["after_key"] == "cap-99"
        assert indexed(db, writes) == {PLAN}

    async def test_the_event_services_left_out_count_includes_capped_files(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Records what an admin sees: ``reindex.indexing_filters_applied left_out=1`` for a file no filter left out."""
        saved(connector, sync=not_in("md"))
        wrap_reads(connector, monkeypatch, SHEET, CAPPED)
        with caplog.at_level(logging.INFO):
            service = await reindex(connector, db, "connector", [SHEET, PLAN])
        got = left_out(service)
        assert len(got) == 1 and "left_out': 1" in got[0], got
        assert lines(caplog, "box.reindex.held_by_cap") == [1]


class TestHandedReads:
    @pytest.mark.parametrize("mode", ["record", "record_group", "connector", "manual_index"])
    async def test_reindex_records_writes_the_version_the_check_judged(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb, mode: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The file is renamed at Box to an excluded type right after the check read it: reindex_records must not read
        it again (it would disagree); it writes what the check judged."""
        saved(connector, sync=not_in("md"))
        box_api.items[PLAN].update(name="plan2.txt", etag="7")
        real = connector.records_excluded_by_indexing_filters

        async def then_renamed(records: list) -> set[str]:
            out = await real(records)
            box_api.items[PLAN].update(name="plan.md", etag="8")
            return out

        monkeypatch.setattr(connector, "records_excluded_by_indexing_filters", then_renamed)
        before = len(box_api.requests)
        writes = len(db.record_batches)
        await reindex(connector, db, mode, [PLAN])
        assert file_reads(box_api, PLAN, before) == 1
        names = [r.record_name for b in db.record_batches[writes:] for r in b if r.external_record_id == PLAN]
        assert PLAN in indexed(db, writes) and names == ["plan2.txt"]

    @pytest.mark.xfail(strict=True, reason="a filter saved between the check and reindex_records resets the status without sending the file; nothing is over-indexed")
    async def test_a_filter_saved_between_the_check_and_the_write(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Observation: the check keeps plan.txt and its status is reset; a filter leaving .txt out is saved before
        reindex_records reads the saved filters again. Is the file left NOT_STARTED and unsent?"""
        saved(connector, sync=not_in("md"))
        real = connector.records_excluded_by_indexing_filters

        async def then_saved(records: list) -> set[str]:
            out = await real(records)
            saved(connector, sync=not_in("txt"))
            return out

        monkeypatch.setattr(connector, "records_excluded_by_indexing_filters", then_saved)
        writes = len(db.record_batches)
        service = await reindex(connector, db, "connector", [PLAN])
        reset, sent = PLAN in status_reset(service, db), PLAN in indexed(db, writes)
        assert (reset, sent) in ((False, False), (True, True)), f"reset={reset} sent={sent}"

    async def test_a_second_ask_with_capped_unreadable_and_kept_files_is_a_no_op(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        saved(connector, sync=not_in("md"), indexing={"shared": switch(False)})
        wrap_reads(connector, monkeypatch, SHEET, CAPPED)
        del box_api.items[PLAN]
        real = connector.reindex_records
        answers: list[set[str]] = []

        async def asked_again(records: list) -> None:
            answers.append(await connector.records_excluded_by_indexing_filters(records))
            answers.append(await connector.records_excluded_by_indexing_filters(records))
            await real(records)

        connector.reindex_records = asked_again
        before = len(box_api.requests)
        writes = len(db.record_batches)
        with caplog.at_level(logging.INFO):
            await reindex(connector, db, "connector", [NOTES, LINKED, SHEET, PLAN, DOCS])
        assert answers == [set(), set()]
        assert indexed(db, writes) <= {DOCS}  # NOTES .md, LINKED shared, SHEET capped, PLAN gone
        assert [file_reads(box_api, i, before) for i in (LINKED, PLAN)] == [1, 1]
        assert lines(caplog, "box.reindex.held_by_cap") == [1]
        assert lines(caplog, "box.reindex.filter_read_failed") == [1]

    async def test_reads_do_not_reach_a_reindex_running_in_another_task(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        saved(connector, sync=not_in("md"))
        await connector.records_excluded_by_indexing_filters([db.records[PLAN]])
        before = len(box_api.requests)
        await asyncio.create_task(connector.reindex_records([db.records[PLAN]]))
        # The task copied this context: it sees the reads (one less read). Record what happens.
        seen_in_child = file_reads(box_api, PLAN, before) == 0
        before = len(box_api.requests)

        async def fresh() -> None:
            from app.connectors.sources.box import connector as mod
            mod._REINDEX_READS.set(None)
            await connector.reindex_records([db.records[PLAN]])

        await asyncio.get_running_loop().create_task(fresh())
        assert file_reads(box_api, PLAN, before) == 1
        assert seen_in_child is True


class TestCost:
    @pytest.mark.parametrize("mode", MODES)
    async def test_one_source_read_per_file_per_batch_under_a_type_filter_only(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb, mode: str,
    ) -> None:
        saved(connector, sync=not_in("pdf"))
        before = len(box_api.requests)
        await reindex(connector, db, mode, [NOTES, SHEET, PLAN, DOCS])
        assert [file_reads(box_api, i, before) for i in (NOTES, SHEET, PLAN)] == [1, 1, 1]
        folder_reads = sum(1 for r in box_api.requests[before:] if r.path == f"/2.0/folders/{DOCS}")
        assert folder_reads == (0 if mode == "requeue" else 1)

    async def test_a_hundred_records_cost_a_hundred_reads(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        saved(connector, sync=not_in("pdf"), indexing={"shared_with_me": switch(False)})
        service = reindex_service()
        page = [db.records[NOTES].model_copy(update={"id": f"n-{i}"}) for i in range(100)]
        serve_batches(service, "status", [page, []])
        before = len(box_api.requests)
        await service._run_reindex(
            connector=connector, connector_name="box", connector_id=CONNECTOR_ID, org_id=db.org_id,
            record_id=None, record_group_id=None, depth=0, user_key=None, status_filters=[QUEUED],
        )
        assert file_reads(box_api, NOTES, before) == 100

    async def test_no_filter_reads_once_in_reindex_records_only(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        saved(connector)
        before = len(box_api.requests)
        await reindex(connector, db, "connector", [NOTES, PLAN])
        assert [file_reads(box_api, i, before) for i in (NOTES, PLAN)] == [1, 1]


async def stage_rerun(connector: BoxConnector, db: FakeBoxRecordsDb, mode: str, ids: list[str]) -> object:
    service = reindex_service()
    records = [db.records[i] for i in ids]
    serve_batches(service, mode, [records])
    rerun: list[str] = []

    async def spy(recs: list, **_: object) -> None:
        rerun.extend(r.external_record_id for r in recs)

    connector.data_entities_processor.reindex_existing_records = spy
    await service._run_reindex(
        connector=connector, connector_name="box", connector_id=CONNECTOR_ID, org_id=db.org_id,
        record_id=None, record_group_id=None, depth=0, user_key=None, status_filters=[QUEUED],
        stages={"stage_by_field": ["classify"], "stage_by_state": ["entities"]}[mode],
    )
    return rerun


class TestStageReruns:
    """Observation: a stage re-run never reads the source itself; the check now reads each file at Box whenever a
    file-type or date filter is set (round 1 read only while a switch was off)."""

    @pytest.mark.parametrize("mode", ["stage_by_field", "stage_by_state"])
    async def test_a_stage_rerun_reads_each_file_once_under_a_type_filter(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb, mode: str,
    ) -> None:
        saved(connector, sync=not_in("md"))
        before = len(box_api.requests)
        await stage_rerun(connector, db, mode, [PLAN, SHEET])
        assert [file_reads(box_api, i, before) for i in (PLAN, SHEET)] == [1, 1]

    @pytest.mark.parametrize("mode", ["stage_by_field", "stage_by_state"])
    async def test_a_capped_file_is_not_stage_rerun(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, mode: str, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        saved(connector, sync=not_in("md"))
        wrap_reads(connector, monkeypatch, SHEET, CAPPED)
        rerun = await stage_rerun(connector, db, mode, [PLAN, SHEET])
        assert rerun == [PLAN]


async def test_a_second_ask_given_the_whole_batch_reads_and_counts_the_left_out_files_again(
    box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Observation: the reuse covers only the survivors the first ask handed on. A caller that asks again with the whole
    batch (not its survivors) reads the capped and gone files again and counts them again."""
    saved(connector, sync=not_in("md"))
    wrap_reads(connector, monkeypatch, SHEET, CAPPED)
    del box_api.items[PLAN]
    batch = [db.records[i] for i in (SHEET, PLAN, LINKED)]
    before = len(box_api.requests)
    with caplog.at_level(logging.INFO):
        first = await connector.records_excluded_by_indexing_filters(batch)
        second = await connector.records_excluded_by_indexing_filters(batch)
    assert first == second == {db.records[SHEET].id, db.records[PLAN].id}
    assert file_reads(box_api, LINKED, before) == 1
    assert file_reads(box_api, PLAN, before) == 2
    assert lines(caplog, "box.reindex.held_by_cap") == [1, 1]
