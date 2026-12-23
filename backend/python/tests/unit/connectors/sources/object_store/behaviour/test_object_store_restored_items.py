"""An object restored in its bucket or container comes back from our trash: S3, MinIO, GCS and Azure Blob.

Restoring an object (removing its delete marker, or undeleting it) gives it back with the time it had, which is before
the last sync, so a listing takes it for one already read. The connectors and the entities processor are real; the
object store is the fake the sync tests use, and our store keeps what a sync deletes in the trash
(``tests/support/trash_store.py``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from object_store_behaviour_fakes import (
    BUCKET,
    CONNECTOR_ID,
    FakeConfigService,
    FakeObjectStore,
    make_connector,
)

from tests.support.trash_store import LIVE, TRASH, RestoredItemContract, TrashWorld

if TYPE_CHECKING:
    from object_store_behaviour_fakes import StoredObject

OTHER = "bucket-2"


class _Bucket:
    """A bucket with ``docs/plan.txt``, and an object written after it, which moves the time of the last sync past it."""

    item = f"{BUCKET}/docs/plan.txt"
    folder = f"{BUCKET}/docs"

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.version_step = 0 if kind in ("s3", "minio") else 1      # GCS and Azure count every write of a stored object
        self.store = FakeObjectStore()
        self.store.put("docs/plan.txt")
        self.store.put("later.txt")
        self.config = FakeConfigService()
        self.trash = TrashWorld(CONNECTOR_ID)
        self.trash.add_user("creator-1")
        self.connector = make_connector(kind, self.store, self.trash.processor, self.trash.provider, self.config)
        self.deleted: StoredObject | None = None

    async def sync(self) -> None:
        await self.connector.run_sync()

    def delete(self) -> None:
        self.deleted = self.store.objects.pop("docs/plan.txt")

    def restore(self) -> None:
        self.store.objects["docs/plan.txt"] = self.deleted

    def where(self, *items: str) -> list[str | None]:
        return [self.trash.where(item) for item in items]


@pytest.fixture(params=["s3", "minio", "gcs", "azure_blob"])
def source(request: pytest.FixtureRequest) -> _Bucket:
    return _Bucket(request.param)


class TestObjectStores(RestoredItemContract):
    async def test_the_folder_it_is_in_comes_back_with_it(self, source: _Bucket) -> None:
        await self.deleted_at_the_source(source)
        assert source.where(source.folder) == [TRASH]      # a folder is there only while something is in it

        source.restore()
        await source.sync()

        assert source.where(source.folder, source.item) == [LIVE, LIVE]
        assert source.trash.inherits_from(source.item) == {source.folder}

    @pytest.mark.parametrize("narrowed", ["folders", "extensions"])
    async def test_an_object_a_filter_now_leaves_out_stays(self, source: _Bucket, narrowed: str) -> None:
        await self.deleted_at_the_source(source)
        if narrowed == "folders":
            source.config.set_folders(["elsewhere"])
        else:
            source.config.set_extensions("not_in", ["txt"])

        source.restore()
        await source.sync()

        assert source.where(source.item) == [TRASH]
        assert source.trash.events == []

    async def test_a_bucket_named_in_the_filter_again_comes_back_with_its_objects(self, source: _Bucket) -> None:
        names = "containers" if source.kind == "azure_blob" else "buckets"
        source.connector.bucket_name = source.connector.container_name = None
        source.connector.data_source.stores[OTHER] = FakeObjectStore()
        source.connector.data_source.stores[OTHER].put("other.txt")
        source.config.set_selection(names, [BUCKET, OTHER])
        await source.sync()
        source.config.set_selection(names, [OTHER])
        await source.sync()
        assert source.where(source.item, f"{BUCKET}/later.txt", f"{OTHER}/other.txt") == [TRASH, TRASH, LIVE]

        source.config.set_selection(names, [BUCKET, OTHER])      # nothing in it changed meanwhile
        await source.sync()

        assert source.where(source.item, f"{BUCKET}/later.txt", f"{OTHER}/other.txt") == [LIVE, LIVE, LIVE]
