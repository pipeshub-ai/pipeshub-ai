"""Box's file type and date filters over what was synced before, against a fake Box API.

The folder and owner filters remove what they leave out once set; so do these: a file synced before that the file type
or date filter leaves out now is removed by the next run that reads it, the full sync a filter change starts or an
event about it. Folders stay, a file whose date the filter needs but Box did not give stays, and clearing the filter
brings the files back.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

from box_behaviour_fakes import (
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    ready_connector,
)

if TYPE_CHECKING:
    from app.connectors.sources.box.connector import BoxConnector

ALICE = "u-alice"
ALICE_EMAIL = "alice@acme.test"
EVERYTHING = {"fold-a", "file-pdf", "file-txt", "file-old"}


def world(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    api.add_user(ALICE, ALICE_EMAIL, "Alice")
    db.active_emails.add(ALICE_EMAIL)
    api.add_folder("fold-a", "Plans", ALICE)
    api.add_file("file-pdf", "a.pdf", ALICE, parent="fold-a", modified_at="2025-06-01T00:00:00Z")
    api.add_file("file-txt", "b.txt", ALICE, parent="fold-a", modified_at="2025-06-01T00:00:00Z")
    api.add_file("file-old", "c.pdf", ALICE, parent="fold-a", modified_at="2020-01-01T00:00:00Z")


def set_filters(connector: BoxConnector, **values: dict[str, Any]) -> None:
    connector.config_service.config["filters"] = {"sync": {"values": values}, "indexing": {"values": {}}}


def again_as_a_full_sync(checkpoints: FakeCheckpointStore) -> None:
    """The next run walks, as after a filter change (its sync points are deleted)."""
    checkpoints.sync_points.clear()


def extensions(*values: str) -> dict[str, Any]:
    return {"operator": "in", "type": "list", "value": list(values)}


def modified_after(iso: str) -> dict[str, Any]:
    """As the UI saves it: epoch milliseconds."""
    start = int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)
    return {"operator": "is_after", "type": "datetime", "value": {"start": start, "end": None}}


def filter_notices(connector: BoxConnector) -> list[str]:
    return [c.kwargs["message"] for c in connector.notify.await_args_list
            if "file type or date filter" in c.kwargs.get("message", "")]


async def synced(box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore) -> BoxConnector:
    world(box_api, db)
    connector = await ready_connector(db, checkpoints)
    await connector.run_sync()
    assert set(db.records) == EVERYTHING
    connector.notify = AsyncMock()
    return connector


class TestAFilterSetAfterTheSync:
    async def test_the_file_type_filter_removes_the_files_it_leaves_out_but_no_folder(
        self, box_api, db, checkpoints
    ) -> None:
        connector = await synced(box_api, db, checkpoints)
        txt = db.records["file-txt"].id
        set_filters(connector, file_extensions=extensions("pdf"))
        again_as_a_full_sync(checkpoints)

        await connector.run_sync()

        assert set(db.records) == {"fold-a", "file-pdf", "file-old"}
        assert db.deleted_records == [txt]
        assert filter_notices(connector) == [
            "1 file(s) synced before are outside the connector's file type or date filter now, and were removed from "
            "PipesHub."
        ]

    async def test_the_modified_date_filter_removes_the_files_it_leaves_out(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)
        set_filters(connector, modified=modified_after("2024-01-01T00:00:00Z"))
        again_as_a_full_sync(checkpoints)

        await connector.run_sync()

        assert set(db.records) == {"fold-a", "file-pdf", "file-txt"}

    async def test_a_file_without_the_date_the_filter_needs_is_not_removed(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.items["file-old"]["modified_at"] = None
        set_filters(connector, modified=modified_after("2024-01-01T00:00:00Z"))
        again_as_a_full_sync(checkpoints)

        await connector.run_sync()

        assert set(db.records) == EVERYTHING
        assert db.deleted_records == []
        assert filter_notices(connector) == []

    async def test_clearing_the_filter_brings_the_files_back(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)
        set_filters(connector, file_extensions=extensions("pdf"))
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        assert "file-txt" not in db.records

        connector.config_service.config.pop("filters")
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()

        assert set(db.records) == EVERYTHING

    async def test_a_run_with_the_filter_unchanged_removes_nothing_more(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)
        set_filters(connector, file_extensions=extensions("pdf"))
        again_as_a_full_sync(checkpoints)
        await connector.run_sync()
        deleted = list(db.deleted_records)
        connector.notify = AsyncMock()

        again_as_a_full_sync(checkpoints)
        await connector.run_sync()

        assert db.deleted_records == deleted
        assert filter_notices(connector) == []


class TestAnEventAboutAFileTheFilterLeavesOut:
    async def test_a_file_renamed_to_a_type_the_filter_leaves_out_is_removed(self, box_api, db, checkpoints) -> None:
        world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        set_filters(connector, file_extensions=extensions("pdf"))
        await connector.run_sync()
        assert set(db.records) == {"fold-a", "file-pdf", "file-old"}
        connector.notify = AsyncMock()
        box_api.items["file-pdf"]["name"] = "a.txt"
        box_api.items["file-pdf"]["etag"] = "1"
        box_api.add_event(
            "RENAME",
            {"item_type": "file", "item_id": "file-pdf", "item_name": "a.txt",
             "owned_by": {"type": "user", "id": ALICE}},
            created_by={"type": "user", "id": ALICE, "login": ALICE_EMAIL},
        )

        await connector.run_sync()

        assert set(db.records) == {"fold-a", "file-old"}
        assert len(filter_notices(connector)) == 1
