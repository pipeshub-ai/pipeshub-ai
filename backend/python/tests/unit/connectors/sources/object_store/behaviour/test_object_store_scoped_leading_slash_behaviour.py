"""A folder filter "d" also covers "/d/...": the scope reads it as "d/..." and the two share record ids.

A listing of "d/" never returns those keys, so a scoped sync lists their spellings too;
otherwise their records are removed as deleted at the source.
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
from app.connectors.core.registry.folder_scope import marker_may_follow

KEYS = ("d/x.txt", "/d/y.txt", "//d/z.txt", "other/o.txt")
SCOPED = {f"{BUCKET}/{p}" for p in ("d", "d/x.txt", "d/y.txt", "d/z.txt")}


@pytest.fixture(params=["s3", "minio", "gcs", "azure_blob"])
def connector(
    request: pytest.FixtureRequest, store: FakeObjectStore, db: FakeRecordsDb,
    checkpoints: FakeCheckpointStore, config: FakeConfigService,
) -> BaseConnector:
    return make_connector(request.param, store, db, checkpoints, config)


def choose(config: FakeConfigService, folder: str) -> None:
    config.sync_filters["folder_paths"] = {"operator": "in", "value": [folder], "type": "list"}


@pytest.mark.asyncio
async def test_narrowing_to_a_folder_keeps_the_records_of_its_leading_slash_keys(connector, store, db, config) -> None:
    for key in KEYS:
        store.put(key)
    await connector.run_sync()
    before = {path: record.id for path, record in db.by_path().items() if path in SCOPED}
    assert set(before) == SCOPED

    choose(config, "d")
    await connector.run_sync()
    await connector.run_sync()

    assert {path: record.id for path, record in db.by_path().items()} == before

    store.delete("/d/y.txt")
    await connector.run_sync()

    assert db.paths() == SCOPED - {f"{BUCKET}/d/y.txt"}


@pytest.mark.asyncio
async def test_a_scoped_first_sync_writes_the_leading_slash_keys(connector, store, db, config) -> None:
    for key in KEYS:
        store.put(key)
    choose(config, "d")

    await connector.run_sync()

    assert db.paths() == SCOPED


@pytest.mark.asyncio
async def test_nothing_is_removed_when_the_look_for_leading_slash_keys_fails(connector, store, db, config) -> None:
    for key in KEYS:
        store.put(key)
    await connector.run_sync()
    records = db.paths()
    choose(config, "d")
    store.fail_prefix = "/"

    await connector.run_incremental_sync()

    assert records - db.paths() <= {f"{BUCKET}/other", f"{BUCKET}/other/o.txt"}
    assert SCOPED <= db.paths()


@pytest.mark.parametrize(("prefix", "folder", "follows"), [
    # "d/" is listed after "/d/", so its marker is still to come.
    ("/d/", "d", True),
    ("//d/", "d", True),
    ("/d/", "e", False),
    ("d/", "d", False),
])
def test_a_marker_spelled_with_fewer_slashes_may_follow_in_a_later_listing(prefix, folder, follows) -> None:
    assert marker_may_follow(prefix, folder, f"{prefix}x.txt") is follows
