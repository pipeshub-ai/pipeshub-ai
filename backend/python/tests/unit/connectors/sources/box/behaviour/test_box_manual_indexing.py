"""Box's indexing switches as a sync applies them: Enable Manual Indexing (as every connector offers it) and Index Items
Shared With Me. There is no switch for what a user shares: their own content stays in their drive's group. A record a switch keeps out is stored AUTO_INDEX_OFF, so "Manual index"
can index it later; every other record is sent for indexing as usual.

alice and dan sync. alice owns Docs (shared with bob), notes.txt, and link.txt (shared by link). eve,
who has no PipesHub account and is not walked, owns Eve's (shared with alice, so shared with her)."""

from __future__ import annotations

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


def test_box_offers_no_switch_for_what_a_user_shares() -> None:
    fields = BoxConnector._connector_metadata["config"]["filters"]["indexing"]["schema"]["fields"]
    assert [f["name"] for f in fields] == ["enable_manual_sync", "shared_with_me"]


async def test_a_shared_by_me_value_saved_before_is_ignored(box_api, db, checkpoints) -> None:
    status = await synced(box_api, db, checkpoints, shared=False)

    assert status[LINKED] != OFF and status[DOCS] != OFF
    assert OFF not in status.values()


async def test_shared_with_me_off_holds_back_only_what_others_shared(box_api, db, checkpoints) -> None:
    status = await synced(box_api, db, checkpoints, shared_with_me=False)

    assert status[EVES] == OFF
    assert status[NOTES] != OFF and status[DOCS] != OFF


@pytest.mark.parametrize("values", [{"shared_with_me": True}, {}])
async def test_switches_on_hold_nothing_back(values: dict[str, bool], box_api, db, checkpoints) -> None:
    status = await synced(box_api, db, checkpoints, **values)

    assert OFF not in status.values()


@pytest.mark.parametrize("values", [
    {"enable_manual_sync": True}, {"shared_with_me": False},
    {"enable_manual_sync": True, "shared_with_me": False},
])
async def test_manual_index_indexes_what_a_switch_held_back(values: dict[str, bool], box_api, db, checkpoints) -> None:
    """"Manual index" reindexes the AUTO_INDEX_OFF records: the reindex re-reads each one at the source and writes it
    again, and the switch that held it back on the sync does not hold it back again."""
    connector, status = await synced_by(box_api, db, checkpoints, **values)
    held = [db.records[ext] for ext, st in status.items() if st == OFF]
    assert held

    # The instance that synced holds the switches it read, as the live connector service's does.
    await connector.reindex_records(held)

    assert all(db.records[r.external_record_id].indexing_status != OFF for r in held)
