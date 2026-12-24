"""Folder markers whose folder ID was another marker's raw key, saved through the fake records store.

"d//" is the folder "/" inside "d", stored under "bucket/d/". Before markers were their folders,
"bucket/d/" was the raw key of the marker "d/". A record still there from then is kept and
becomes the folder's, with what is stored below it, rather than deleted and replaced.
"""

import pytest
from object_store_behaviour_fakes import (
    BUCKET,
    FakeCheckpointStore,
    FakeConfigService,
    FakeObjectStore,
    FakeRecordsDb,
    make_connector,
)

from app.connectors.core.base.connector.connector_service import BaseConnector


def path(key: str) -> str:
    return f"{BUCKET}/{key}"


@pytest.fixture(params=["s3", "minio", "gcs"])
def kind(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def connector(
    kind: str, store: FakeObjectStore, db: FakeRecordsDb, checkpoints: FakeCheckpointStore, config: FakeConfigService,
) -> BaseConnector:
    return make_connector(kind, store, db, checkpoints, config)


def leave_a_legacy_record_at(db: FakeRecordsDb, external_id: str, record_id: str) -> None:
    """Make the record at ``external_id`` one a marker saved under its raw key: its own id, a content revision."""
    stored = db.by_path()[external_id]
    del db.records[stored.id]
    db.records[record_id] = stored.model_copy(update={"id": record_id, "external_revision_id": "legacy-content"})


class TestARecordLeftAtANestedMarkersFolderId:
    @pytest.mark.asyncio
    async def test_it_stays_the_folders_record_with_what_is_stored_below_it(self, connector, store, db) -> None:
        store.put("d/", "")
        store.put("d//", "")
        store.put("d//x.txt", "x")
        await connector.run_sync()
        # "d/" was converted to "bucket/d"; its old record at "bucket/d/" never moved and "d//" has none of its own.
        leave_a_legacy_record_at(db, path("d/"), "legacy-d")
        assert db.by_path()[path("d//x.txt")].parent_external_record_id == path("d/")

        # Incremental: x.txt is unchanged and not listed again, so only its stored link keeps it in the folder.
        await connector.run_incremental_sync()

        folder = db.by_path()[path("d/")]
        assert folder.id == "legacy-d", "the record is kept, not deleted and replaced"
        # Now the folder "/" inside "d", not the marker "d/" it was saved for.
        assert folder.record_name == "/" and folder.parent_external_record_id == path("d")
        assert folder.external_revision_id != "legacy-content"
        # Deleting it would detach what is below it, and with soft delete a save restores it anyway.
        assert db.deleted == []
        assert db.by_path()[path("d//x.txt")].parent_external_record_id == path("d/")
