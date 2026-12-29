"""A file ``report.pdf`` and a folder marker ``report.pdf/`` are two objects, so they keep two records.

A marker is the folder its key stands for, "bucket/report.pdf", which is also the file's id. While
the file is there, the marker keeps its raw key ("bucket/report.pdf/"), the id it always had in S3 and GCS.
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

from app.config.constants.arangodb import MimeTypes
from app.connectors.core.base.connector.connector_service import BaseConnector

FOLDER = MimeTypes.FOLDER.value


def path(key: str) -> str:
    return f"{BUCKET}/{key}"


@pytest.fixture(params=["s3", "minio", "gcs", "azure_blob"])
def kind(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture(params=[1, 2, 100], ids=lambda n: f"batch-{n}")
def connector(
    request: pytest.FixtureRequest, kind: str, store: FakeObjectStore, db: FakeRecordsDb,
    checkpoints: FakeCheckpointStore, config: FakeConfigService,
) -> BaseConnector:
    # The file may be saved, or still queued, when its marker is reached.
    connector = make_connector(kind, store, db, checkpoints, config)
    connector.batch_size = request.param
    return connector


def settle(store: FakeObjectStore) -> None:
    """Put a newer object, so the next checkpoint is past everything stored so far: an incremental sync skips it as unchanged."""
    store.put("zz.txt", "later")


def assert_both(db: FakeRecordsDb) -> None:
    records = {k: r for k, r in db.by_path().items() if k != path("zz.txt")}
    assert set(records) == {path("report.pdf"), path("report.pdf/")}
    file, folder = records[path("report.pdf")], records[path("report.pdf/")]
    assert file.is_file and file.mime_type != FOLDER and file.external_revision_id
    assert not folder.is_file and folder.mime_type == FOLDER
    assert folder.record_name == "report.pdf" and folder.parent_external_record_id is None
    assert file.id != folder.id


class TestAFileBesideAMarkerOfItsName:
    @pytest.mark.asyncio
    async def test_both_keep_a_record_of_their_own_sync_after_sync(self, connector, store, db) -> None:
        store.put("report.pdf", "content")
        store.put("report.pdf/", "")
        settle(store)
        await connector.run_sync()
        assert_both(db)
        ids = {k: r.id for k, r in db.by_path().items()}

        await connector.run_incremental_sync()
        await connector.run_sync()

        assert_both(db)
        assert {k: r.id for k, r in db.by_path().items()} == ids
        assert db.deleted == []

    @pytest.mark.asyncio
    async def test_a_marker_added_later_leaves_the_files_record_alone(self, connector, store, db) -> None:
        store.put("report.pdf", "content")
        await connector.run_sync()
        file_id = db.by_path()[path("report.pdf")].id
        store.put("report.pdf/", "")

        await connector.run_incremental_sync()

        assert_both(db)
        assert db.by_path()[path("report.pdf")].id == file_id

    @pytest.mark.asyncio
    async def test_a_file_added_beside_an_unchanged_marker_leaves_it_a_record(self, connector, store, db) -> None:
        store.put("report.pdf/", "")
        settle(store)
        await connector.run_sync()
        assert db.paths() == {path("report.pdf"), path("zz.txt")}
        store.put("report.pdf", "content")

        await connector.run_incremental_sync()

        assert_both(db)

    @pytest.mark.asyncio
    async def test_a_deleted_files_record_goes_and_the_marker_takes_its_folder_id(self, connector, store, db) -> None:
        store.put("report.pdf", "content")
        store.put("report.pdf/", "")
        settle(store)
        await connector.run_sync()
        file_id = db.by_path()[path("report.pdf")].id
        store.delete("report.pdf")

        await connector.run_incremental_sync()

        assert file_id in db.deleted, "the marker must not keep the content of a file that is gone"
        assert db.paths() == {path("report.pdf/"), path("zz.txt")}

        await connector.run_incremental_sync()

        assert db.paths() == {path("report.pdf"), path("zz.txt")}
        assert db.by_path()[path("report.pdf")].mime_type == FOLDER

    @pytest.mark.asyncio
    async def test_a_deleted_marker_leaves_only_the_file(self, connector, store, db) -> None:
        store.put("report.pdf", "content")
        store.put("report.pdf/", "")
        settle(store)
        await connector.run_sync()
        store.delete("report.pdf/")

        await connector.run_incremental_sync()

        assert db.paths() == {path("report.pdf"), path("zz.txt")}
        assert db.by_path()[path("report.pdf")].is_file


class TestAnEmptyFileRenamedBesideAnUnconvertedMarker:
    @pytest.mark.asyncio
    async def test_it_keeps_its_record_when_the_lookup_finds_the_marker_first(self, kind, connector, store, db) -> None:
        if kind == "azure_blob":
            pytest.skip("Azure never stored a content revision on a marker")
        store.put("old.txt", "")
        await connector.run_sync()
        file = db.by_path()[path("old.txt")]
        # As stored before the upgrade: every empty object has the same revision, and the store
        # answers the revision lookup with any one of its records. Here the marker's comes first.
        marker = file.model_copy(update={
            "id": "legacy", "record_name": "z", "external_record_id": path("z/"), "path": "z/",
            "is_file": False, "mime_type": FOLDER, "is_internal": True,
        })
        db.records = {"legacy": marker, file.id: file}
        store.put("z/", "")
        store.rename("old.txt", "new.txt")

        await connector.run_incremental_sync()

        records = db.by_path()
        assert records[path("new.txt")].id == file.id, "a rename keeps the record"
        assert records[path("z")].id == "legacy"
        assert db.deleted == []
