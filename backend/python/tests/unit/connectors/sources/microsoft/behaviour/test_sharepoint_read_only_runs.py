"""SharePoint Online, read-only, against the fake Microsoft 365 stub: every client the connector builds refuses a write, and a write
refused anywhere fails the operation that made it (a sync run, a reindex, a stream), even where the code caught it.

Also the run-level freshness cases a run decides itself: a library PipesHub cannot read past the bound, and a
confirmation stamped in the future.
"""

from __future__ import annotations

import contextlib
import functools
from datetime import datetime, timezone

import pytest
from kiota_abstractions.method import Method
from kiota_abstractions.request_information import RequestInformation
from ms_graph_fakes import _StubAdapter
from msgraph.generated.models.drive_item import DriveItem
from test_sharepoint_online_sync_behaviour import (  # noqa: F401  (fixtures)
    OPS_ID,
    RECORD_GROUPS,
    RECORDS,
    api,
    connector,
    drive_path,
    graph_error,
    page,
    serve_eng_and_ops,
    stored_nodes,
)

from app.connectors.sources.microsoft.sharepoint_online.connector import (
    PERMISSION_RESCAN_SYNC_POINT_KEY,
    SharePointConnector,
)
from app.connectors.sources.microsoft.sharepoint_online.sync_health import SharePointSyncIncomplete
from app.sources.client.http.read_only import SourceWriteRefused
from tests.support.read_only_census import ClientCensus, assert_every_client_refuses_writes


@pytest.fixture(autouse=True)
def hourly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SHAREPOINT_PERMISSION_RESCAN_HOURS", raising=False)


async def confirmed_hours_ago(connector: SharePointConnector, hours: float) -> None:
    at = int(datetime.now(timezone.utc).timestamp() * 1000 - hours * 3_600_000)
    await connector.drive_delta_sync_point.update_sync_point(
        PERMISSION_RESCAN_SYNC_POINT_KEY, sync_point_data={"at": at, "keepOnFullSync": True}
    )


async def write(connector: SharePointConnector, plant: str) -> None:
    """A write sent the way the connector could send one, caught by its caller."""
    with contextlib.suppress(Exception):
        if plant == "graph_delete":
            await connector.client.drives.by_drive_id("d").items.by_drive_item_id("x").delete()
        elif plant == "graph_patch_through_the_probe":
            await connector._graph_probe(functools.partial(
                connector.client.drives.by_drive_id("d").items.by_drive_item_id("x").patch, DriveItem()))
        elif plant == "rest_post":
            async with connector._read_only.httpx_client() as client:
                await client.post("https://contoso.sharepoint.com/_api/web/lists", json={})
        elif plant == "batch_with_write":
            info = RequestInformation(Method.POST, "https://graph.microsoft.com/v1.0/$batch")
            info.set_stream_content(b'{"requests":[{"id":"1","method":"DELETE","url":"/drives/d/items/x"}]}',
                                    "application/json")
            await connector.client.request_adapter.send_primitive_async(info, "bytes", {})


PLANTS = ["graph_delete", "graph_patch_through_the_probe", "rest_post", "batch_with_write"]


@pytest.fixture
async def synced(connector, api, db) -> SharePointConnector:  # noqa: F811
    serve_eng_and_ops(api)
    await connector.run_sync()
    return connector


def plant_in_run(connector: SharePointConnector, monkeypatch: pytest.MonkeyPatch, plant: str) -> None:
    original = connector._sync_site_content

    async def planted(group: object) -> None:
        await write(connector, plant)
        await original(group)

    monkeypatch.setattr(connector, "_sync_site_content", planted)


class TestEveryClientRefusesWrites:
    async def test_every_client_a_sync_a_reindex_a_stream_and_a_connection_test_build(
        self, api, db, checkpoints, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        from sharepoint_behaviour_fakes import ready_connector

        census = ClientCensus().watch(monkeypatch)
        serve_eng_and_ops(api)
        built = await ready_connector(api, db, checkpoints)
        await built.run_sync()
        await built.reindex_records([db.records["i1"]])
        await built.stream_record(db.records["i1"])
        await built.test_connection_and_access()

        # The harness hands the Azure credential a requests session on this adapter: its sign-in, not SharePoint.
        assert await assert_every_client_refuses_writes(census, monkeypatch, sign_in=lambda client: isinstance(
            getattr(client, "adapters", {}).get("https://"), _StubAdapter)) >= 2


class TestARefusedWriteFailsTheOperation:
    @pytest.mark.parametrize("plant", PLANTS)
    async def test_a_run_whose_code_caught_it_fails_and_confirms_nothing(
        self, synced, checkpoints, monkeypatch: pytest.MonkeyPatch, plant: str
    ) -> None:
        # Past the interval, inside the bound: this run reads every item, so a clean one would confirm them.
        await confirmed_hours_ago(synced, 1.5)
        before = checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)
        plant_in_run(synced, monkeypatch, plant)

        with pytest.raises(SourceWriteRefused):
            await synced.run_sync()

        assert checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY) == before

    async def test_a_refusal_in_an_earlier_run_does_not_fail_the_next(
        self, synced, checkpoints, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await confirmed_hours_ago(synced, 1.5)
        before = checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"]
        with monkeypatch.context() as m:
            plant_in_run(synced, m, "graph_delete")
            with pytest.raises(SourceWriteRefused):
                await synced.run_sync()

        await synced.run_sync()

        assert checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"] > before

    async def test_a_reindex_whose_code_caught_it_fails(self, synced, db, monkeypatch: pytest.MonkeyPatch) -> None:
        original = synced._check_and_fetch_updated_record

        async def planted(*args: object, **kwargs: object) -> object:
            await write(synced, "graph_delete")
            return await original(*args, **kwargs)

        monkeypatch.setattr(synced, "_check_and_fetch_updated_record", planted)

        with pytest.raises(SourceWriteRefused):
            await synced.reindex_records([db.records["i1"]])

    async def test_a_stream_whose_code_caught_it_fails(self, synced, db, monkeypatch: pytest.MonkeyPatch) -> None:
        original = synced.get_signed_url

        async def planted(record: object) -> object:
            await write(synced, "rest_post")
            return await original(record)

        monkeypatch.setattr(synced, "get_signed_url", planted)

        with pytest.raises(SourceWriteRefused):
            await synced.stream_record(db.records["i1"])


class TestTheRunLevelBound:
    @pytest.mark.parametrize(("hours", "kept"), [(1.5, True), (2.5, False)])
    async def test_a_site_whose_libraries_cannot_be_listed_keeps_its_access_only_inside_the_bound(
        self, synced, api, db, hours: float, kept: bool
    ) -> None:
        api.on("GET", drive_path(OPS_ID), graph_error(503, "serviceNotAvailable"))
        await confirmed_hours_ago(synced, hours)

        with contextlib.suppress(SharePointSyncIncomplete):  # the run fails; what it keeps is the point
            await synced.run_sync()

        assert (f"{RECORD_GROUPS}/{OPS_ID}" in stored_nodes(db)) is kept

    async def test_a_confirmation_stamped_in_the_future_is_past_the_bound(self, synced, api, db) -> None:
        """Stamped by a clock 3 h fast, or read after the clock was set back: it proves nothing."""
        api.on("GET", "/v1.0/sites", page([]))
        api.on("GET", f"/v1.0/sites/{OPS_ID}", graph_error(503, "serviceNotAvailable"))
        await confirmed_hours_ago(synced, -3)

        with contextlib.suppress(SharePointSyncIncomplete):  # the run fails; what it keeps is the point
            await synced.run_sync()

        assert f"{RECORD_GROUPS}/{OPS_ID}" not in stored_nodes(db)
        assert f"{RECORDS}/i1" in stored_nodes(db)
