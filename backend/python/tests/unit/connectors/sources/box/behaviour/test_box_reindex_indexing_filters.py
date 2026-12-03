"""Box's saved file-type, date and sharing filters hold in every kind of reindex.

Driven over the fake Box API with the real Box SDK, the real connector and the real reindex (``EventService``). Each
reindex runs in a process that never synced the connector, so the instance holds no filters: what it leaves out is what
the saved ones say. A Box sync writes nothing for a file the file-type or date filters leave out and removes nothing
already stored, so a reindex leaves such a record as it is. A sync stores a file the sharing switches turn off as
``AUTO_INDEX_OFF``; a reindex leaves that one as it is too. Neither is published, and neither has its status reset.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    ready_connector,
)

from app.config.constants.arangodb import ProgressStatus
from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterSettingsUnavailableError,
)
from app.connectors.sources.box.governor import BudgetExhausted
from app.sources.client.box.box import BoxResponse
from tests.unit.connectors.core.folder_id_world import reindex_service, serve_batches

if TYPE_CHECKING:
    from app.connectors.services.event_service import EventService
    from app.connectors.sources.box.connector import BoxConnector

ALICE, BOB = "11", "12"
OUTSIDER = "99"                   # owns content shared with alice, and is no user of this Box account
DOCS, PLAN, NOTES, SHEET, LINKED, THEIRS = "101", "102", "103", "104", "105", "106"
QUEUED, OFF = ProgressStatus.QUEUED.value, ProgressStatus.AUTO_INDEX_OFF.value
# What a user starts from the UI: a record (and what is under it), a record group, the connector by status, and
# "Manual index" (the connector's AUTO_INDEX_OFF records). The file-type re-queue asks the same question.
MODES = ["record", "record_group", "connector", "manual_index", "requeue"]
BATCH_MODE = {"record": "folder", "record_group": "record_group", "connector": "status", "manual_index": "status",
              "requeue": "requeue"}
MARCH_2024 = int(datetime(2024, 3, 1, tzinfo=timezone.utc).timestamp() * 1000)


def world(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    """alice owns Docs/plan.txt, notes.md, sheet.xlsx (modified in May 2024) and link.pdf (shared by link); outsider's
    theirs.pdf is shared with alice. Every other file was modified in February 2024."""
    for user_id, name in ((ALICE, "alice"), (BOB, "bob")):
        api.add_user(user_id, f"{name}@acme.test", name.title())
        db.active_emails.add(f"{name}@acme.test")
    api.add_folder(DOCS, "Docs", ALICE)
    api.add_file(PLAN, "plan.txt", ALICE, parent=DOCS)
    api.add_file(NOTES, "notes.md", ALICE)
    api.add_file(SHEET, "sheet.xlsx", ALICE, modified_at="2024-05-01T00:00:00Z")
    api.add_file(LINKED, "link.pdf", ALICE, shared_link_access="open")
    api.add_file(THEIRS, "theirs.pdf", OUTSIDER)
    api.collaborate(THEIRS, ALICE)


def saved(connector: BoxConnector, *, sync: dict[str, Any] | None = None, indexing: dict[str, Any] | None = None) -> None:
    connector.config_service.config["filters"] = {
        "sync": {"values": sync or {}}, "indexing": {"values": indexing or {}},
    }


def switch(value: bool) -> dict[str, Any]:
    return {"operator": "is", "type": "boolean", "value": value}


async def synced(box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore) -> BoxConnector:
    """Everything synced with no filters and queued; the connector a process that never synced holds."""
    world(box_api, db)
    syncing = await ready_connector(db, checkpoints)
    await syncing.run_sync()
    assert {DOCS, PLAN, NOTES, SHEET, LINKED, THEIRS} <= set(db.records)
    for record in db.records.values():
        record.org_id, record.indexing_status = db.org_id, QUEUED
    return await ready_connector(db, checkpoints, config_service=syncing.config_service)


async def reindex(connector: BoxConnector, db: FakeBoxRecordsDb, mode: str, ids: list[str]) -> EventService:
    service = reindex_service()
    records = [db.records[i] for i in ids]
    if mode == "manual_index":
        for record in records:
            record.indexing_status = OFF
    serve_batches(service, BATCH_MODE[mode], [records])
    if mode == "requeue":
        await service._requeue_records(connector, CONNECTOR_ID, db.org_id, [r.id for r in records])
        return service
    await service._run_reindex(
        connector=connector, connector_name="box", connector_id=CONNECTOR_ID, org_id=db.org_id,
        record_id=db.records[DOCS].id if mode == "record" else None,
        record_group_id="rg1" if mode == "record_group" else None,
        depth=-1 if mode in ("record", "record_group") else 0, user_key=None,
        status_filters=[OFF if mode == "manual_index" else QUEUED],
    )
    return service


def indexed(db: FakeBoxRecordsDb, since: int = 0) -> set[str]:
    """What the reindex sent for indexing: published as stored, or written again with a status that is indexed."""
    rewritten = {r.external_record_id for batch in db.record_batches[since:] for r in batch if r.indexing_status != OFF}
    return {r.external_record_id for r in db.reindexed} | rewritten


def status_reset(service: EventService, db: FakeBoxRecordsDb) -> set[str]:
    by_id = {r.id: e for e, r in db.records.items()}
    calls = service.graph_provider.update_indexing_status_for_record_ids.await_args_list
    return {by_id[i] for call in calls for i in call.args[0] if i in by_id}


@pytest.fixture
async def connector(box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore) -> BoxConnector:
    return await synced(box_api, db, checkpoints)


class TestSyncFilters:
    @pytest.mark.parametrize("mode", MODES)
    async def test_a_file_type_left_out_is_not_indexed_and_keeps_its_status(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, mode: str,
    ) -> None:
        saved(connector, sync={"file_extensions": {"operator": "not_in", "type": "multiselect", "value": ["md"]}})
        writes = len(db.record_batches)

        service = await reindex(connector, db, mode, [NOTES, PLAN])

        assert NOTES not in indexed(db, writes) and NOTES not in status_reset(service, db)
        assert PLAN in indexed(db, writes)
        assert NOTES in db.records, "a Box sync removes nothing a file-type filter leaves out"

    @pytest.mark.parametrize("mode", MODES)
    async def test_only_the_file_types_kept_are_indexed(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, mode: str,
    ) -> None:
        saved(connector, sync={"file_extensions": {"operator": "in", "type": "multiselect", "value": ["txt"]}})
        writes = len(db.record_batches)

        await reindex(connector, db, mode, [NOTES, PLAN])

        assert indexed(db, writes) == {PLAN}

    @pytest.mark.parametrize("mode", MODES)
    async def test_a_file_modified_outside_the_saved_range_is_not_indexed(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, mode: str,
    ) -> None:
        saved(connector, sync={"modified": {"operator": "is_after", "type": "datetime",
                                            "value": {"start": MARCH_2024, "end": None}}})
        writes = len(db.record_batches)

        service = await reindex(connector, db, mode, [NOTES, SHEET])

        assert NOTES not in indexed(db, writes) and NOTES not in status_reset(service, db)
        assert SHEET in indexed(db, writes)

    @pytest.mark.parametrize("mode", MODES)
    async def test_a_file_created_outside_the_saved_range_is_not_indexed(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, mode: str,
    ) -> None:
        saved(connector, sync={"created": {"operator": "is_after", "type": "datetime",
                                           "value": {"start": MARCH_2024, "end": None}}})
        writes = len(db.record_batches)

        service = await reindex(connector, db, mode, [NOTES, PLAN])

        assert indexed(db, writes) == set() and not status_reset(service, db) & {NOTES, PLAN}


class TestSharingSwitches:
    @pytest.mark.parametrize("mode", MODES)
    async def test_items_shared_by_me_switched_off_are_not_indexed(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, mode: str,
    ) -> None:
        saved(connector, indexing={"shared": switch(False)})
        writes = len(db.record_batches)

        service = await reindex(connector, db, mode, [LINKED, NOTES])

        assert LINKED not in indexed(db, writes) and LINKED not in status_reset(service, db)
        assert NOTES in indexed(db, writes)

    @pytest.mark.parametrize("mode", MODES)
    async def test_items_shared_with_me_switched_off_are_not_indexed(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, mode: str,
    ) -> None:
        saved(connector, indexing={"shared_with_me": switch(False)})
        writes = len(db.record_batches)

        service = await reindex(connector, db, mode, [THEIRS, LINKED])

        assert THEIRS not in indexed(db, writes) and THEIRS not in status_reset(service, db)
        assert LINKED in indexed(db, writes)

    async def test_the_shared_by_me_switch_leaves_what_is_shared_with_me(
        self, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        """As a sync reads them, a file shared with this Box account is not one shared by its users."""
        saved(connector, indexing={"shared": switch(False)})

        excluded = await connector.records_excluded_by_indexing_filters([db.records[THEIRS], db.records[LINKED]])

        assert excluded == {db.records[LINKED].id}

    async def test_a_file_whose_sharing_cannot_be_read_is_left_out(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        saved(connector, indexing={"shared": switch(False)})
        del box_api.items[NOTES]

        excluded = await connector.records_excluded_by_indexing_filters([db.records[NOTES], db.records[PLAN]])

        assert excluded == {db.records[NOTES].id}

    async def test_manual_indexing_does_not_turn_the_sharing_switches_off(
        self, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        """With manual indexing on, every record waits as AUTO_INDEX_OFF for "Manual index": the switches it leaves
        on still index what they cover. (The outsider's file has no drive to read it as, so a Box reindex reads and
        sends it in no mode, with or without filters: only the check's own answer is asserted for it.)"""
        saved(connector, indexing={"enable_manual_sync": switch(True), "shared": switch(True)})
        writes = len(db.record_batches)

        await reindex(connector, db, "manual_index", [LINKED, NOTES])

        assert indexed(db, writes) == {LINKED, NOTES}
        assert await connector.records_excluded_by_indexing_filters([db.records[THEIRS]]) == set()


class TestSavedFiltersUnreadable:
    @pytest.mark.parametrize("mode", MODES)
    async def test_a_failed_read_stops_the_reindex_before_any_status_changes(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, mode: str,
    ) -> None:
        saved(connector, indexing={"shared": switch(False)})
        writes = len(db.record_batches)
        connector.config_service.config = None

        with pytest.raises(FilterSettingsUnavailableError):
            await reindex(connector, db, mode, [LINKED, NOTES])

        assert indexed(db, writes) == set()

    async def test_the_check_reads_the_saved_filters_not_the_instance(
        self, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        saved(connector, indexing={"shared": switch(False)})

        excluded = await connector.records_excluded_by_indexing_filters([db.records[LINKED], db.records[NOTES]])

        assert excluded == {db.records[LINKED].id}
        assert not connector.indexing_filters, "the instance never synced: its own filters are empty"


async def test_no_saved_filter_reads_nothing_at_the_source(
    box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb,
) -> None:
    before = len(box_api.requests)

    excluded = await connector.records_excluded_by_indexing_filters([db.records[LINKED], db.records[NOTES]])

    assert excluded == set() and len(box_api.requests) == before


def not_in(*exts: str) -> dict[str, Any]:
    return {"file_extensions": {"operator": "not_in", "type": "multiselect", "value": list(exts)}}


def file_reads(box_api: FakeBoxApi, item_id: str, since: int = 0) -> int:
    return sum(1 for r in box_api.requests[since:] if r.method == "GET" and r.path == f"/2.0/files/{item_id}")


class TestChangedAtSource:
    """The check judges each file as the reindex will write it: as read at the source now, not as stored."""

    @pytest.mark.parametrize("mode", MODES)
    async def test_a_file_renamed_at_the_source_to_a_type_left_out_is_not_indexed(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb, mode: str,
    ) -> None:
        saved(connector, sync=not_in("md"))
        box_api.items[PLAN].update(name="plan.md", etag="1")
        writes = len(db.record_batches)

        service = await reindex(connector, db, mode, [PLAN])

        assert PLAN not in indexed(db, writes) and PLAN not in status_reset(service, db)

    @pytest.mark.parametrize("mode", MODES)
    async def test_a_file_edited_at_the_source_past_a_modified_before_bound_is_not_indexed(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb, mode: str,
    ) -> None:
        saved(connector, sync={"modified": {"operator": "is_before", "type": "datetime",
                                            "value": {"start": None, "end": MARCH_2024}}})
        box_api.items[PLAN].update(modified_at="2024-06-01T00:00:00Z", sha1="sha-new", etag="1")
        writes = len(db.record_batches)

        service = await reindex(connector, db, mode, [PLAN])

        assert PLAN not in indexed(db, writes) and PLAN not in status_reset(service, db)

    @pytest.mark.parametrize("mode", MODES)
    async def test_a_file_renamed_at_the_source_to_a_type_kept_is_indexed(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb, mode: str,
    ) -> None:
        saved(connector, sync=not_in("md"))
        box_api.items[NOTES].update(name="notes.txt", etag="1")
        writes = len(db.record_batches)

        await reindex(connector, db, mode, [NOTES])

        assert NOTES in indexed(db, writes)

    async def test_an_unchanged_file_the_filter_keeps_is_indexed(
        self, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        saved(connector, sync=not_in("md"))
        writes = len(db.record_batches)

        await reindex(connector, db, "connector", [PLAN])

        assert PLAN in indexed(db, writes)

    async def test_renamed_in_a_process_that_loaded_the_filters_keeps_its_status(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        """Not reset to NOT_STARTED and then dropped, which would leave it unsent until the next sync."""
        saved(connector, sync=not_in("md"))
        await connector._load_scope()
        box_api.items[PLAN].update(name="plan.md", etag="1")
        writes = len(db.record_batches)

        service = await reindex(connector, db, "connector", [PLAN])

        assert PLAN not in indexed(db, writes) and PLAN not in status_reset(service, db)

    async def test_a_process_holding_older_filters_indexes_what_the_saved_ones_keep(
        self, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        """The instance still leaves .md out; the saved filters no longer do. The reindex writes by the saved ones, so
        the file it reset is sent, not dropped."""
        saved(connector, sync=not_in("md"))
        await connector._load_scope()
        saved(connector)
        writes = len(db.record_batches)

        service = await reindex(connector, db, "connector", [NOTES])

        assert NOTES in status_reset(service, db) and NOTES in indexed(db, writes)


    @pytest.mark.parametrize("mode", ["connector", "requeue"])
    async def test_a_process_holding_an_older_sharing_switch_writes_by_the_saved_one(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb, mode: str,
    ) -> None:
        """The instance still has "shared" off; the saved switch is on again. A shared file changed at the source is
        written by the saved switch, as the check that let it through judged it, not as AUTO_INDEX_OFF."""
        saved(connector, indexing={"shared": switch(False)})
        await connector._load_scope()
        saved(connector)
        box_api.items[LINKED].update(etag="1")
        writes = len(db.record_batches)

        await reindex(connector, db, mode, [LINKED])

        assert LINKED in indexed(db, writes)
        assert db.records[LINKED].indexing_status != OFF


class TestSourceReads:
    @pytest.mark.parametrize("mode", ["record", "record_group", "connector", "manual_index"])
    async def test_each_file_is_read_once_per_reindex_while_a_switch_is_off(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb, mode: str,
    ) -> None:
        saved(connector, sync=not_in("pdf"), indexing={"shared": switch(False)})
        before = len(box_api.requests)
        writes = len(db.record_batches)

        await reindex(connector, db, mode, [NOTES, SHEET, PLAN])

        assert indexed(db, writes) == {NOTES, SHEET, PLAN}
        assert [file_reads(box_api, i, before) for i in (NOTES, SHEET, PLAN)] == [1, 1, 1]

    async def test_a_second_ask_in_the_same_batch_reads_and_counts_nothing_again(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A second caller of the check in the batch (as a second reindex hook would be) is asked about the survivors of the
        first: it reads none of them at the source, leaves none out, and the reindex still reads each file once."""
        saved(connector, indexing={"shared": switch(False)})
        real = connector.reindex_records
        answers: list[set[str]] = []

        async def asked_again_first(records: list) -> None:
            answers.append(await connector.records_excluded_by_indexing_filters(records))
            await real(records)

        connector.reindex_records = asked_again_first
        del box_api.items[SHEET]
        before = len(box_api.requests)
        writes = len(db.record_batches)

        with caplog.at_level(logging.INFO):
            await reindex(connector, db, "connector", [NOTES, LINKED, SHEET, PLAN])

        assert answers == [set()]
        assert indexed(db, writes) == {NOTES, PLAN}
        assert [file_reads(box_api, i, before) for i in (NOTES, LINKED, SHEET, PLAN)] == [1, 1, 1, 1]
        assert [r.records for r in caplog.records if r.getMessage() == "box.reindex.filter_read_failed"] == [1]

    async def test_a_file_the_call_cap_refuses_is_held_by_the_cap_not_filtered(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Left as it is (not sent, status kept, as reindex_records leaves a capped file unsent) and counted as held by
        the cap, not as read and filtered."""
        saved(connector, indexing={"shared": switch(False)})
        real_for_user = connector.data_source.for_user

        def capped_for_notes(owner: str) -> object:
            ds = real_for_user(owner)
            real_get = ds.files_get_file_by_id

            async def get(file_id: str, **kw: object) -> object:
                if file_id == NOTES:
                    return BoxResponse(success=False, error="capped", code=BudgetExhausted.code)
                return await real_get(file_id, **kw)

            ds.files_get_file_by_id = get
            return ds

        monkeypatch.setattr(connector.data_source, "for_user", capped_for_notes)
        writes = len(db.record_batches)

        with caplog.at_level(logging.INFO):
            service = await reindex(connector, db, "connector", [NOTES, PLAN])

        assert NOTES not in indexed(db, writes) and NOTES not in status_reset(service, db)
        assert PLAN in indexed(db, writes)
        assert [r.records for r in caplog.records if r.getMessage() == "box.reindex.held_by_cap"] == [1]
        assert not [r for r in caplog.records if r.getMessage() == "box.reindex.filter_read_failed"]


class TestDuringTheReindex:
    async def test_a_switch_saved_between_batches_holds_for_the_next_batch(
        self, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        """Batch 1 is a full page (100) of unshared copies; the "shared" switch is saved off before batch 2 is fetched;
        batch 2 holds the shared file, which is neither reset nor sent."""
        service = reindex_service()
        first = [db.records[NOTES].model_copy(update={"id": f"copy-{i}"}) for i in range(100)]
        second = [db.records[LINKED]]
        serve_batches(service, "status", [first, second])
        calls = {"n": 0}

        async def by_status(**_: object) -> list:
            calls["n"] += 1
            if calls["n"] == 2:
                saved(connector, indexing={"shared": switch(False)})
                return second
            return first

        service.graph_provider.get_records_by_status = AsyncMock(side_effect=by_status)
        writes = len(db.record_batches)
        await service._run_reindex(
            connector=connector, connector_name="box", connector_id=CONNECTOR_ID, org_id=db.org_id,
            record_id=None, record_group_id=None, depth=0, user_key=None, status_filters=[QUEUED],
        )
        assert calls["n"] == 2
        assert NOTES in indexed(db, writes)
        assert LINKED not in indexed(db, writes) and LINKED not in status_reset(service, db)

    @pytest.mark.parametrize("mode", MODES)
    async def test_a_read_failing_at_the_indexing_check_stops_before_any_status_change(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, mode: str,
    ) -> None:
        """The sync-filter check reads the saved filters first and succeeds; the indexing check's own read fails."""
        saved(connector, indexing={"shared": switch(False)})
        config = connector.config_service
        real = config.get_config
        reads = {"n": 0}

        async def second_read_fails(path: str, *a: object, **k: object) -> object:
            if path == f"/services/connectors/{CONNECTOR_ID}/config":
                reads["n"] += 1
                if reads["n"] >= 2:
                    raise RuntimeError("config store down")
            return await real(path, *a, **k)

        config.get_config = second_read_fails
        writes = len(db.record_batches)
        service = reindex_service()
        records = [db.records[LINKED], db.records[NOTES]]
        if mode == "manual_index":
            for r in records:
                r.indexing_status = OFF
        serve_batches(service, BATCH_MODE[mode], [records])
        with pytest.raises(FilterSettingsUnavailableError):
            if mode == "requeue":
                await service._requeue_records(connector, CONNECTOR_ID, db.org_id, [r.id for r in records])
            else:
                await service._run_reindex(
                    connector=connector, connector_name="box", connector_id=CONNECTOR_ID, org_id=db.org_id,
                    record_id=db.records[DOCS].id if mode == "record" else None,
                    record_group_id="rg1" if mode == "record_group" else None,
                    depth=-1 if mode in ("record", "record_group") else 0, user_key=None,
                    status_filters=[OFF if mode == "manual_index" else QUEUED],
                )
        assert reads["n"] >= 2, "both checks read the saved filters"
        assert indexed(db, writes) == set() and status_reset(service, db) == set()


class TestSharedAndSharedWithMe:
    async def test_an_outsiders_file_with_a_shared_link_follows_only_the_shared_with_me_switch(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        """As the sync reads it: a file shared with me is never "shared by me", link or not."""
        box_api.items[THEIRS]["shared_link_access"] = "open"
        theirs = db.records[THEIRS]
        saved(connector, indexing={"shared": switch(False)})
        assert await connector.records_excluded_by_indexing_filters([theirs]) == set()
        saved(connector, indexing={"shared_with_me": switch(False)})
        assert await connector.records_excluded_by_indexing_filters([theirs]) == {theirs.id}
        saved(connector, indexing={"shared": switch(False), "shared_with_me": switch(False)})
        assert await connector.records_excluded_by_indexing_filters([theirs]) == {theirs.id}

    async def test_both_switches_off_keep_an_unshared_own_file(
        self, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        saved(connector, indexing={"shared": switch(False), "shared_with_me": switch(False)})
        got = await connector.records_excluded_by_indexing_filters(
            [db.records[NOTES], db.records[LINKED], db.records[THEIRS]])
        assert got == {db.records[LINKED].id, db.records[THEIRS].id}

    async def test_a_drive_owner_who_cannot_be_acted_as_leaves_that_owners_files_out(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        saved(connector, indexing={"shared": switch(False)})

        def refused(_owner: str) -> object:
            raise RuntimeError("cannot act as user")

        monkeypatch.setattr(connector.data_source, "for_user", refused)
        got = await connector.records_excluded_by_indexing_filters([db.records[NOTES], db.records[LINKED]])
        assert got == {db.records[NOTES].id, db.records[LINKED].id}


class TestOddRecords:
    async def test_folders_are_never_left_out(self, connector: BoxConnector, db: FakeBoxRecordsDb) -> None:
        saved(connector, sync={"file_extensions": {"operator": "in", "type": "multiselect", "value": ["txt"]},
                               "created": {"operator": "is_after", "type": "datetime",
                                           "value": {"start": MARCH_2024, "end": None}}},
              indexing={"shared": switch(False), "shared_with_me": switch(False)})
        assert await connector.records_excluded_by_indexing_filters([db.records[DOCS]]) == set()

    async def test_a_name_with_no_extension_follows_the_operator(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        box_api.items[NOTES]["name"] = "README"
        rec = db.records[NOTES]
        saved(connector, sync={"file_extensions": {"operator": "in", "type": "multiselect", "value": ["txt"]}})
        assert await connector.records_excluded_by_indexing_filters([rec]) == {rec.id}
        saved(connector, sync=not_in("md"))
        assert await connector.records_excluded_by_indexing_filters([rec]) == set()

    async def test_an_upper_case_extension_matches(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        box_api.items[NOTES]["name"] = "NOTES.MD"
        rec = db.records[NOTES]
        saved(connector, sync=not_in("md"))
        assert await connector.records_excluded_by_indexing_filters([rec]) == {rec.id}

    async def test_missing_source_dates_leave_a_file_out_only_under_a_date_filter(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        box_api.items[SHEET].update(modified_at=None, created_at=None)
        rec = db.records[SHEET]
        saved(connector, sync={"modified": {"operator": "is_after", "type": "datetime",
                                            "value": {"start": MARCH_2024, "end": None}}})
        assert await connector.records_excluded_by_indexing_filters([rec]) == {rec.id}
        saved(connector, sync=not_in("md"))
        assert await connector.records_excluded_by_indexing_filters([rec]) == set()

    async def test_the_date_boundary_is_the_syncs(
        self, box_api: FakeBoxApi, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        box_api.items[SHEET]["modified_at"] = "2024-03-01T00:00:00Z"
        rec = db.records[SHEET]
        values = {"modified": {"operator": "is_after", "type": "datetime", "value": {"start": MARCH_2024, "end": None}}}
        saved(connector, sync=values)
        filters = FilterCollection.from_dict(values, None)
        kept_by_the_sync = connector._should_include_file(
            {"type": "file", "name": "sheet.xlsx", "modified_at": "2024-03-01T00:00:00+00:00",
             "created_at": "2024-01-01T00:00:00+00:00"},
            filters, connector._get_date_filters(filters),
        )
        assert (rec.id not in await connector.records_excluded_by_indexing_filters([rec])) == kept_by_the_sync

    async def test_a_file_with_no_drive_and_no_user_to_read_it_as_is_judged_as_stored(
        self, connector: BoxConnector, db: FakeBoxRecordsDb,
    ) -> None:
        theirs = db.records[THEIRS]
        assert not theirs.external_record_group_id
        connector.current_user_id = None
        saved(connector, sync=not_in("pdf"))
        assert await connector.records_excluded_by_indexing_filters([theirs]) == {theirs.id}
        saved(connector, sync=not_in("md"))
        assert await connector.records_excluded_by_indexing_filters([theirs]) == set()


class TestOrderWithSyncFilters:
    async def test_a_record_outside_the_folder_filter_is_removed_and_never_reaches_the_indexing_check(
        self, connector: BoxConnector, db: FakeBoxRecordsDb, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        saved(connector, sync={"folder_ids": {"operator": "not_in", "type": "list", "value": [DOCS]}, **not_in("txt")})
        asked: list[list[str]] = []
        real = connector.records_excluded_by_indexing_filters

        async def spy(records: list) -> set[str]:
            asked.append(sorted(r.external_record_id for r in records))
            return await real(records)

        monkeypatch.setattr(connector, "records_excluded_by_indexing_filters", spy)
        writes = len(db.record_batches)
        await reindex(connector, db, "connector", [PLAN, NOTES])
        assert PLAN not in db.records or not db.live(PLAN), "PLAN sits under the excluded folder: removed"
        assert all(PLAN not in a for a in asked), "a removed record is not asked about again"
        assert NOTES in indexed(db, writes)
