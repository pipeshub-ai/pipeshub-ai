"""Box, read-only, against the fake Box API with the real SDK: every client the connector builds refuses a write, and a
write refused anywhere fails the operation that made it (a sync run, an incremental run, a reindex, opening a file),
even where the code caught it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from box_behaviour_fakes import (
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    ready_connector,
)

from app.sources.client.http.read_only import SourceWriteRefused
from tests.support.read_only_census import (
    ClientCensus,
    assert_every_client_refuses_writes,
    read_body_offline,
)

if TYPE_CHECKING:
    from app.connectors.sources.box.connector import BoxConnector

ALICE, ALICE_EMAIL = "u-alice", "alice@acme.test"


def world(api: FakeBoxApi, db: FakeBoxRecordsDb) -> None:
    api.add_user(ALICE, ALICE_EMAIL, "Alice")
    db.active_emails.add(ALICE_EMAIL)
    api.add_file("file-1", "plan.pdf", ALICE)


async def write(connector: BoxConnector) -> None:
    """A write through the data source, which answers a refusal as a failed response rather than raising it."""
    response = await connector.data_source.files_delete_file_by_id("file-1")
    assert not response.success


def plant_in_scope_read(connector: BoxConnector, monkeypatch: pytest.MonkeyPatch) -> None:
    """In the scope read, which every run does after its start: a refusal there must survive to the run's end."""
    original = connector._load_scope

    async def planted() -> None:
        await write(connector)
        await original()

    monkeypatch.setattr(connector, "_load_scope", planted)


@pytest.fixture
async def synced(box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore) -> BoxConnector:
    world(box_api, db)
    connector = await ready_connector(db, checkpoints)
    await connector.run_sync()
    return connector


class TestEveryClientRefusesWrites:
    async def test_every_client_the_runs_a_reindex_a_file_open_and_a_connection_test_build(
        self, box_api, db, checkpoints, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        census = ClientCensus().watch(monkeypatch)
        world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        await connector.run_incremental_sync()
        await connector.reindex_records([db.records["file-1"]])
        await read_body_offline(await connector.stream_record(db.records["file-1"]), monkeypatch)
        assert census.aiohttp_sessions, "the file's download session was built and seen"
        await connector.test_connection_and_access()

        assert await assert_every_client_refuses_writes(census, monkeypatch) >= 1
        assert box_api.calls("DELETE", "/2.0/files/1") == [] and box_api.calls("PUT", "/2.0/files/1") == []


class TestARefusedWriteFailsTheOperation:
    async def test_a_first_run_whose_code_caught_it_fails(
        self, box_api, db, checkpoints, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world(box_api, db)
        connector = await ready_connector(db, checkpoints)
        plant_in_scope_read(connector, monkeypatch)

        with pytest.raises(SourceWriteRefused):
            await connector.run_sync()

        assert box_api.calls("DELETE", "/2.0/files/file-1") == []

    async def test_a_later_run_that_reads_the_event_stream_fails(self, synced, monkeypatch: pytest.MonkeyPatch) -> None:
        """run_sync goes on to the incremental read, which starts its own part of the run: the refusal stays."""
        plant_in_scope_read(synced, monkeypatch)

        with pytest.raises(SourceWriteRefused):
            await synced.run_sync()

    async def test_an_incremental_run_fails(self, synced, monkeypatch: pytest.MonkeyPatch) -> None:
        plant_in_scope_read(synced, monkeypatch)

        with pytest.raises(SourceWriteRefused):
            await synced.run_incremental_sync()

    async def test_a_refusal_in_an_earlier_run_does_not_fail_the_next(
        self, synced, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with monkeypatch.context() as m:
            plant_in_scope_read(synced, m)
            with pytest.raises(SourceWriteRefused):
                await synced.run_sync()

        await synced.run_sync()

    async def test_a_reindex_whose_code_caught_it_fails(self, synced, db, monkeypatch: pytest.MonkeyPatch) -> None:
        original = synced._process_box_entry

        async def planted(*args: object, **kwargs: object) -> object:
            await write(synced)
            return await original(*args, **kwargs)

        monkeypatch.setattr(synced, "_process_box_entry", planted)

        with pytest.raises(SourceWriteRefused):
            await synced.reindex_records([db.records["file-1"]])

    async def test_opening_a_file_whose_code_caught_it_fails(self, synced, db, monkeypatch: pytest.MonkeyPatch) -> None:
        original = synced.get_signed_url

        async def planted(record: object) -> object:
            await write(synced)
            return await original(record)

        monkeypatch.setattr(synced, "get_signed_url", planted)

        with pytest.raises(SourceWriteRefused):
            await synced.stream_record(db.records["file-1"])
