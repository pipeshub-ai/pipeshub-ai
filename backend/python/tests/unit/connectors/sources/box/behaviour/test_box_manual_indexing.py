"""Box's one indexing switch as a sync applies it: Enable Manual Indexing, as every connector offers it. A record it keeps
out is stored AUTO_INDEX_OFF, so "Manual index" can index it later; otherwise every record is sent for indexing.

There is no switch for shared items: each item is stored once, as its owner's, and everyone who sees it gets access to
that record, so "shared by me" or "shared with me" would depend on who looks. Values saved for the old switches are
ignored.

alice and dan sync. alice owns Docs (shared with bob), notes.txt, and link.txt (shared by link). eve, who has no
PipesHub account and is not walked, owns Eve's (shared with alice)."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

import pytest
from box_behaviour_fakes import (
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    ccg_config,
    ready_connector,
)
from test_box_scope_behaviour import ALICE, DOCS, NOTES, PLAN, SPEC, SUB, company

from app.config.constants.arangodb import ProgressStatus
from app.connectors.sources.box.connector import BoxConnector

EVE, EVES, EVE_FILE, LINKED = "15", "401", "402", "108"
OFF = ProgressStatus.AUTO_INDEX_OFF.value


def switches(**values: bool) -> dict[str, Any]:
    return {"sync": {"values": {}}, "indexing": {
        "values": {k: {"operator": "is", "type": "boolean", "value": v} for k, v in values.items()},
    }}


async def synced(box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, **values: bool) -> dict[str, str]:
    return (await synced_by(box_api, db, checkpoints, **values))[1]


async def synced_by(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, **values: bool,
) -> tuple[BoxConnector, dict[str, str]]:
    company(box_api, db)
    box_api.add_file(LINKED, "link.txt", ALICE, shared_link_access="open")
    box_api.add_user(EVE, "eve@acme.test", "Eve")
    box_api.add_folder(EVES, "Eve's", EVE)
    box_api.add_file(EVE_FILE, "eve.txt", EVE, parent=EVES)
    box_api.collaborate(EVES, ALICE)
    connector = await ready_connector(db, checkpoints, ccg_config(**switches(**values)) if values else None)
    await connector.run_sync()
    return connector, {ext: r.indexing_status for ext, r in db.records.items()}


def test_box_offers_enable_manual_indexing_like_the_other_connectors() -> None:
    fields = BoxConnector._connector_metadata["config"]["filters"]["indexing"]["schema"]["fields"]
    manual = next(f for f in fields if f["name"] == "enable_manual_sync")
    assert manual["displayName"] == "Enable Manual Indexing" and manual["defaultValue"] is False


async def test_no_switch_set_indexes_everything(box_api, db, checkpoints) -> None:
    status = await synced(box_api, db, checkpoints)

    assert {DOCS, NOTES, LINKED, EVE_FILE} <= set(status)
    assert OFF not in status.values()


async def test_manual_indexing_on_stores_every_record_to_be_indexed_by_hand(box_api, db, checkpoints) -> None:
    status = await synced(box_api, db, checkpoints, enable_manual_sync=True)

    assert {DOCS, SUB, SPEC, PLAN, NOTES, LINKED, EVE_FILE} <= set(status)
    assert set(status.values()) == {OFF}


async def test_manual_indexing_off_indexes_as_if_unset(box_api, db, checkpoints) -> None:
    status = await synced(box_api, db, checkpoints, enable_manual_sync=False)

    assert OFF not in status.values()


def test_box_offers_only_enable_manual_indexing() -> None:
    fields = BoxConnector._connector_metadata["config"]["filters"]["indexing"]["schema"]["fields"]
    assert [f["name"] for f in fields] == ["enable_manual_sync"]


@pytest.mark.parametrize("values", [{"shared": False}, {"shared_with_me": False}, {"shared": False, "shared_with_me": False}])
async def test_values_saved_for_the_old_sharing_switches_are_ignored(values: dict[str, bool], box_api, db, checkpoints) -> None:
    status = await synced(box_api, db, checkpoints, **values)

    assert status[LINKED] != OFF and status[DOCS] != OFF and status[EVES] != OFF
    assert OFF not in status.values()


@pytest.mark.parametrize("values", [{"enable_manual_sync": True}, {"enable_manual_sync": True, "shared_with_me": False}])
async def test_manual_index_indexes_what_a_switch_held_back(values: dict[str, bool], box_api, db, checkpoints) -> None:
    """"Manual index" reindexes the AUTO_INDEX_OFF records: the reindex re-reads each one at the source and writes it
    again, and the switch that held it back on the sync does not hold it back again."""
    connector, status = await synced_by(box_api, db, checkpoints, **values)
    held = [db.records[ext] for ext, st in status.items() if st == OFF]
    assert held

    # The instance that synced holds the switches it read, as the live connector service's does.
    await connector.reindex_records(held)

    assert all(db.records[r.external_record_id].indexing_status != OFF for r in held)


async def test_manual_indexing_turned_off_then_a_crash_mid_full_sync_leaves_nothing_held_once_the_owed_full_sync_runs(
    box_api, db, checkpoints,
) -> None:
    """Manual Indexing on, then off: the full sync that follows is killed mid-walk, so the records it had not reached are
    still stored AUTO_INDEX_OFF. The run owes a full sync (the stale-sync repair keeps ``pendingFullSync``); a full sync
    saves every item again, and with the switch off none of them is held back."""
    from box_walk_worlds import platform_full_sync_ends as platform_full_sync

    _, status = await synced_by(box_api, db, checkpoints, enable_manual_sync=True)
    assert set(status.values()) == {OFF}

    # The process dies while it lists Sub: everything past that point keeps the status the first run stored.
    killed = await ready_connector(db, checkpoints, ccg_config(**switches(enable_manual_sync=False)))
    reached, release = box_api.hold("GET", f"/2.0/folders/{SUB}/items")
    run = asyncio.ensure_future(platform_full_sync(killed, checkpoints, db))
    try:
        assert await asyncio.get_running_loop().run_in_executor(None, reached.wait, 10)
        run.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run
    finally:
        release.set()
    held = {ext for ext, r in db.records.items() if r.indexing_status == OFF}
    assert SPEC in held, "the crash did not leave records AUTO_INDEX_OFF: the case is not tested"

    restarted = await ready_connector(db, checkpoints, ccg_config(**switches(enable_manual_sync=False)))
    await platform_full_sync(restarted, checkpoints, db)

    assert {DOCS, SUB, SPEC, PLAN, NOTES, LINKED, EVE_FILE} <= set(db.records)
    assert {ext for ext, r in db.records.items() if r.indexing_status == OFF} == set()


async def test_manual_indexing_turned_off_then_a_kill_in_the_prep_is_cleared_by_the_owed_full_sync(box_api, db, checkpoints) -> None:
    """Manual Indexing on, then off, and the process dies in the full sync's prep, before the sync points are deleted: the
    event-stream cursor is still stored, so an incremental run would follow it and save none of the unchanged records again.
    Only the full sync the stale-sync repair keeps owed (``pendingFullSync``) re-decides them."""
    from box_walk_worlds import platform_full_sync_ends as platform_full_sync

    _, status = await synced_by(box_api, db, checkpoints, enable_manual_sync=True)
    assert set(status.values()) == {OFF}
    assert checkpoints.cursor(), "the first run stored no event-stream cursor: the case is not tested"

    restarted = await ready_connector(db, checkpoints, ccg_config(**switches(enable_manual_sync=False)))
    await platform_full_sync(restarted, checkpoints, db)

    assert {ext for ext, r in db.records.items() if r.indexing_status == OFF} == set()
