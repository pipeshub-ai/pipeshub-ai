"""Labels and typed links for saved Box folders that have no stored record.

The folder filter is Not in only, and an excluded folder is neither read nor stored
(``test_box_scope_behaviour.py::TestExcludedFolders``). So after the first sync no saved folder has a record. The
walk still meets each one in its owner's tree, and remembers that owner; the pickers read the folder as that owner,
then as the connector's admin, then as the service account. A folder is "not found" only when every one of them
answers that it is not there.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from box_behaviour_fakes import (
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    ready_connector,
)
from test_box_scope_behaviour import (
    ALICE,
    DOCS,
    PRIV,
    SUB,
    company,
    filters,
    listed,
    login,
    no_full_sync_retry_owed,  # noqa: F401 - autouse fixture
    scoped_connector,
)

from app.connectors.core.registry.filters import SyncFilterKey
from app.connectors.sources.box.pickers import PickerCallFailed

pytestmark = pytest.mark.asyncio
FOLDERS = SyncFilterKey.FOLDER_IDS.value


def _folder_reads(api: FakeBoxApi, folder_id: str, since: int = 0) -> list[str | None]:
    return [r.as_user for r in api.requests[since:] if r.path == f"/2.0/folders/{folder_id}"]


async def _synced_without(api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, *excluded: str):  # noqa: ANN202
    company(api, db)
    connector = await scoped_connector(db, checkpoints, folder_ids=listed("not_in", *excluded))
    await connector.run_sync()
    for folder_id in excluded:
        assert folder_id not in db.records
    return connector


async def test_an_excluded_folder_still_has_its_label_after_the_sync(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _synced_without(box_api, db, checkpoints, DOCS)
    since = len(box_api.requests)

    labels = await connector.get_filter_option_labels(FOLDERS, [DOCS])

    assert [(o.id, o.label) for o in labels] == [(DOCS, f"Docs — {login(ALICE)}")]
    # Read as alice, whom the walk met as its owner: the service account cannot see her folder.
    assert _folder_reads(box_api, DOCS, since) == [ALICE]


async def test_an_excluded_nested_folder_is_read_as_the_owner_of_its_tree(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _synced_without(box_api, db, checkpoints, SUB)

    labels = await connector.get_filter_option_labels(FOLDERS, [SUB])

    assert [(o.id, o.label) for o in labels] == [(SUB, f"Docs / Sub — {login(ALICE)}")]


async def test_the_owner_is_remembered_across_a_restart(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    await _synced_without(box_api, db, checkpoints, DOCS)
    restarted = await ready_connector(db, checkpoints, None)
    restarted.config_service.config["filters"] = filters(folder_ids=listed("not_in", DOCS))

    labels = await restarted.get_filter_option_labels(FOLDERS, [DOCS])

    assert [o.id for o in labels] == [DOCS]


async def test_an_owner_that_could_not_be_saved_is_saved_when_the_walk_meets_the_folder_again(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector = await _synced_without(box_api, db, checkpoints, DOCS)
    store = connector.box_cursor_sync_point
    real, writes = store.update_sync_point, []

    async def refused_once(key: str, data: dict) -> None:
        writes.append(data)
        if len(writes) == 1:
            raise RuntimeError("checkpoint store unavailable")
        await real(key, data)

    monkeypatch.setattr(store, "update_sync_point", refused_once)

    await connector._remember_folder_owner(DOCS, {"id": "8"})
    await connector._remember_folder_owner(DOCS, {"id": "8"})

    assert len(writes) == 2
    assert await connector.folder_filter_owners(fresh=True) == {DOCS: "8"}


async def test_a_renamed_excluded_folder_shows_its_new_name(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _synced_without(box_api, db, checkpoints, DOCS)
    box_api.items[DOCS]["name"] = "Docs 2027"

    labels = await connector.get_filter_option_labels(FOLDERS, [DOCS])

    assert [o.label for o in labels] == [f"Docs 2027 — {login(ALICE)}"]


async def test_a_folder_no_sync_met_is_read_as_the_connectors_admin(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    """Made after the last sync: no record and no owner met. Alice set up the connector and owns it."""
    connector = await _synced_without(box_api, db, checkpoints, DOCS)
    db.creator = SimpleNamespace(email=login(ALICE))
    box_api.add_folder("120", "New", ALICE, parent=PRIV)
    since = len(box_api.requests)

    labels = await connector.get_filter_option_labels(FOLDERS, ["120"])

    assert [(o.id, o.label) for o in labels] == [("120", f"Private / New — {login(ALICE)}")]
    assert _folder_reads(box_api, "120", since) == [ALICE]


async def test_a_deleted_excluded_folder_is_not_found(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _synced_without(box_api, db, checkpoints, DOCS)
    box_api.trash(DOCS)

    assert await connector.get_filter_option_labels(FOLDERS, [DOCS]) == []


async def test_an_outage_reading_as_the_owner_fails_the_lookup_not_reports_missing(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _synced_without(box_api, db, checkpoints, DOCS)
    box_api.fail("GET", f"/2.0/folders/{DOCS}", 503, times=50, as_user=ALICE)

    with pytest.raises(PickerCallFailed) as raised:
        await connector.get_filter_option_labels(FOLDERS, [DOCS])

    assert raised.value.status == 503


# ---- a pasted ID or link of a folder with no record ------------------------------------------------------------------


@pytest.mark.parametrize("typed", [SUB, f"https://app.box.com/folder/{SUB}"])
async def test_a_typed_id_or_link_of_an_excluded_folder_is_the_one_option(
    typed: str, box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _synced_without(box_api, db, checkpoints, SUB)

    got = await connector.get_filter_options(FOLDERS, search=typed)

    assert [(o.id, o.label) for o in got.options] == [(SUB, f"Docs / Sub — {login(ALICE)}")]


async def test_a_typed_link_of_a_new_folder_is_read_as_the_connectors_admin(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _synced_without(box_api, db, checkpoints, DOCS)
    db.creator = SimpleNamespace(email=login(ALICE))
    box_api.add_folder("120", "New", ALICE, parent=PRIV)

    got = await connector.get_filter_options(FOLDERS, search="app.box.com/folder/120")

    assert [o.id for o in got.options] == ["120"]


async def test_control_a_synced_folder_has_its_label(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _synced_without(box_api, db, checkpoints, DOCS)
    assert db.records[PRIV].external_record_group_id == ALICE

    labels = await connector.get_filter_option_labels(FOLDERS, [PRIV])

    assert [o.id for o in labels] == [PRIV]
