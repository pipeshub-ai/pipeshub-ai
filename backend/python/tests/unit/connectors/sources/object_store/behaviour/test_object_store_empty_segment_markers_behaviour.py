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

from app.config.constants.arangodb import DeleteSource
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


def legacy_copy(db: FakeRecordsDb, template_id: str, external_id: str, record_id: str, revision: str) -> None:
    """A marker record as it was stored under its raw key, before markers were their folders."""
    template = db.records[template_id]
    db.records[record_id] = template.model_copy(
        update={"id": record_id, "external_record_id": external_id, "external_revision_id": revision}
    )


class TestAMarkerWhoseKeyListsBeforeAnotherMarkersFolder:
    @pytest.mark.asyncio
    async def test_each_markers_record_moves_to_its_own_folder(self, connector, store, db) -> None:
        # "/d//" (the folder "/" inside "d") lists before "d/", whose folder "bucket/d" it needs as a parent.
        store.put("/d//", "")
        store.put("d/", "")
        await connector.run_sync()
        template = db.by_path()[path("d")].id
        legacy_copy(db, template, path("d/"), "legacy-d", "legacy-d-content")
        legacy_copy(db, template, path("d//"), "legacy-dd", "legacy-dd-content")
        for record_id in [r.id for r in db.records.values() if r.id not in ("legacy-d", "legacy-dd")]:
            del db.records[record_id]

        await connector.run_sync()
        await connector.run_sync()

        records = db.by_path()
        assert records[path("d")].id == "legacy-d", "d/'s record moved to its folder, not left behind"
        assert records[path("d/")].id == "legacy-dd"
        assert db.deleted == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("needs_it", "marker", "folder"), [
        # "/d/" keeps "d/"'s ID ("bucket/d/": leading slashes drop) and lists after "//d//".
        pytest.param("//d//", "/d/", "d", id="marker-with-a-leading-slash"),
        # "/!d/" lists after "!d/x.txt": "!" sorts before "/".
        pytest.param("!d/x.txt", "/!d/", "!d", id="name-sorting-before-a-slash"),
    ])
    async def test_a_marker_listed_after_a_key_that_needs_its_folder_moves_there_first(
            self, connector, store, db, needs_it, marker, folder) -> None:
        store.put(needs_it, "" if needs_it.endswith("/") else "x")
        store.put(marker, "")
        await connector.run_sync()
        template = db.by_path()[path(folder)].id
        legacy_copy(db, template, path(f"{folder}/"), "legacy", "legacy-content")
        for record_id in [r.id for r in db.records.values() if r.id != "legacy"]:
            del db.records[record_id]

        await connector.run_sync()

        assert db.by_path()[path(folder)].id == "legacy", "the marker's record moved to its folder, not left behind"
        assert db.deleted == []

    @pytest.mark.asyncio
    async def test_markers_set_aside_move_before_what_needs_their_folders(self, connector, store, db) -> None:
        # "//d///" and "/d//" both list before "d/" and wait for its record to move to "bucket/d".
        # "//d///" (the folder "/" inside "d/") also needs "/d//"'s folder: that marker goes first.
        for key in ("//d///", "/d//", "d/"):
            store.put(key, "")
        await connector.run_sync()
        template = db.by_path()[path("d")].id
        legacy_copy(db, template, path("d/"), "legacy-d", "legacy-d-content")
        legacy_copy(db, template, path("d//"), "legacy-dd", "legacy-dd-content")
        for record_id in [r.id for r in db.records.values() if r.id not in ("legacy-d", "legacy-dd")]:
            del db.records[record_id]

        await connector.run_sync()

        records = db.by_path()
        assert records[path("d")].id == "legacy-d"
        assert records[path("d/")].id == "legacy-dd"
        assert path("d//") in records, "the folder inside it is written in the same run"
        assert db.deleted == []

    @pytest.mark.asyncio
    async def test_a_marker_gone_from_the_bucket_holds_nothing_back(self, connector, store, db) -> None:
        # "d/" was deleted before the upgrade: no listing reaches it, so "/d//" must not wait for it.
        store.put("/d//", "")
        store.put("d/", "")
        await connector.run_sync()
        template = db.by_path()[path("d")].id
        legacy_copy(db, template, path("d/"), "legacy-d", "legacy-d-content")
        legacy_copy(db, template, path("d//"), "legacy-dd", "legacy-dd-content")
        for record_id in [r.id for r in db.records.values() if r.id not in ("legacy-d", "legacy-dd")]:
            del db.records[record_id]
        store.delete("d/")

        await connector.run_sync()

        assert db.records["legacy-dd"].external_record_id == path("d/"), "/d//'s record moved to its folder"
        assert path("d") in db.paths()


class TestASavedListingPosition:
    @pytest.mark.asyncio
    async def test_marks_the_pages_before_it_written(self, kind, connector, store, db, checkpoints) -> None:
        keys = ["a.txt", "b.txt", "c.txt", "d.txt", "e.txt"]
        for key in keys:
            store.put(key, key)
        connector.batch_size = 100  # nothing flushes for size: only the saved position can
        if kind == "gcs":
            # GCS pages by batch size; a page whose objects leave fewer records ends with a partial batch.
            list_blobs = connector.data_source.list_blobs

            async def pages_of_two(*args: object, **kwargs: object) -> object:
                return await list_blobs(*args, **{**kwargs, "max_results": 2})

            connector.data_source.list_blobs = pages_of_two
        positions: list[tuple[str, set[str]]] = []
        update = checkpoints.update_sync_point

        async def noting(key: str, data: dict) -> None:
            token = data.get("page_token") or data.get("continuation_token")
            if token:
                positions.append((token, db.paths()))
            await update(key, data)

        checkpoints.update_sync_point = noting

        await connector.run_sync()

        assert positions, "a listing over pages saves its position"
        for token, written in positions:
            # The fake's token counts the keys listed before it.
            assert {path(k) for k in keys[:int(token)]} <= written, "a saved position's pages are written before it"

    @pytest.mark.asyncio
    async def test_is_not_saved_past_a_failed_object(self, kind, connector, store, db, checkpoints) -> None:
        # An interrupted run resumes from the saved position: one past a failed object would skip it.
        for key in ["a.txt", "b.txt", "c.txt", "d.txt", "e.txt"]:
            store.put(key, key)
        if kind == "gcs":
            list_blobs = connector.data_source.list_blobs

            async def pages_of_two(*args: object, **kwargs: object) -> object:
                return await list_blobs(*args, **{**kwargs, "max_results": 2})

            connector.data_source.list_blobs = pages_of_two
        name = "_process_gcs_object" if kind == "gcs" else "_process_s3_object"
        process = getattr(connector, name)

        async def failing_b(obj: dict, *args: object, **kwargs: object) -> object:
            if obj.get("Key") == "b.txt":
                raise RuntimeError("b.txt could not be processed")
            return await process(obj, *args, **kwargs)

        setattr(connector, name, failing_b)
        saved: list[str] = []
        update = checkpoints.update_sync_point

        async def noting(key: str, data: dict) -> None:
            token = data.get("page_token") or data.get("continuation_token")
            if token:
                saved.append(token)
            await update(key, data)

        checkpoints.update_sync_point = noting

        await connector.run_sync()

        assert all(int(token) <= 1 for token in saved), f"saved past b.txt (index 1): {saved}"


class TestAListingResumedPastAMarker:
    @pytest.mark.asyncio
    async def test_waits_for_a_listing_from_the_start_to_move_its_record(self, kind, connector, store, db, checkpoints) -> None:
        # "////d/" keeps the ID "d/" had ("bucket/d/": leading slashes drop) and lists before
        # "d/x.txt". A listing resumed past it can't tell how many slashes it had, so "d/x.txt" waits.
        store.put("////d/", "")
        store.put("d/x.txt", "x")
        await connector.run_sync()
        template = db.by_path()[path("d")].id
        legacy_copy(db, template, path("d/"), "legacy", "legacy-content")
        for record_id in [r.id for r in db.records.values() if r.id != "legacy"]:
            del db.records[record_id]
        field = "page_token" if kind == "gcs" else "continuation_token"
        listing = next(p for p in checkpoints.sync_points.values() if field in p)
        # Resumed after the first key, as a run interrupted there leaves it.
        listing.update({field: "1", "listing_started_at": 0, "last_sync_time": None})

        await connector.run_sync()

        assert path("d") not in db.paths(), "the folder is not written where the marker's record moves"
        assert db.records["legacy"].external_record_id == path("d/")
        assert listing[field] is None, "the next run lists from the start"

        await connector.run_sync()

        assert db.by_path()[path("d")].id == "legacy", "the marker's record moved to its folder"
        assert db.by_path()[path("d/x.txt")].parent_external_record_id == path("d")
        assert db.deleted == []


class TestATrashedMarkerRecordUnderItsRawKey:
    @pytest.mark.asyncio
    async def test_one_the_connector_trashed_is_not_moved_and_the_folder_is_written(
            self, connector, store, db, checkpoints) -> None:
        # A move of a trashed record is skipped by the processor, so moving it would write no folder.
        store.put("d/", "")
        await connector.run_sync()
        legacy_copy(db, db.by_path()[path("d")].id, path("d/"), "legacy", "legacy-content")
        db.records["legacy"] = db.records["legacy"].model_copy(
            update={"is_deleted": True, "delete_source": DeleteSource.CONNECTOR}
        )
        for record_id in [r.id for r in db.records.values() if r.id != "legacy"]:
            del db.records[record_id]

        checkpoints.sync_points.clear()
        await connector.run_sync()

        assert db.by_path()[path("d")].id != "legacy"
        # Its raw key is not listed any more, so the sweep removes it like any other trashed record.
        assert db.moved == [] and db.deleted == ["legacy"]
