"""SharePoint Online, read-only, against the fake Microsoft 365 stub: every client the connector builds refuses a
write, and a write refused anywhere fails the operation that made it (a sync run, a reindex, a stream), even where
the code caught it.

Also the run-level freshness cases a run decides itself: a library PipesHub cannot read past the bound, and a
confirmation stamped in the future.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from kiota_abstractions.method import Method
from kiota_abstractions.request_information import RequestInformation
from ms_graph_fakes import MicrosoftCloudStub, _StubAdapter, json_response
from msgraph.generated.models.drive_item import DriveItem
from sharepoint_behaviour_fakes import LIST_ID, SITE_URL
from test_sharepoint_online_sync_behaviour import (  # noqa: F401  (fixtures)
    DRIVE_ID,
    GROUPS_DELTA,
    OPS_DRIVE,
    OPS_ID,
    OPS_REST,
    PAGES,
    RECORD_GROUPS,
    RECORDS,
    SITE_ID,
    api,
    connector,
    delta_pages,
    delta_path,
    delta_url,
    drive_path,
    drive_payload,
    file_item,
    graph_error,
    groups_delta_url,
    page,
    root_item,
    serve_eng_and_ops,
    serve_group,
    site_page,
    stored_nodes,
    user_member,
)

import app.connectors.sources.microsoft.sharepoint_online.connector as sharepoint_connector
from app.connectors.sources.microsoft.common.account_check import (
    UNCONFIRMED_SYNCS_BEFORE_CLOSE,
)
from app.connectors.sources.microsoft.sharepoint_online.connector import (
    GRAPH_PERMISSION_SYNC_POINT_KEY,
    PERMISSION_MODEL_SYNC_POINT_KEY,
    PERMISSION_MODEL_VERSION,
    PERMISSION_RESCAN_SYNC_POINT_KEY,
    SharePointConnector,
)
from app.connectors.sources.microsoft.sharepoint_online.sync_health import (
    SharePointSyncIncomplete,
)
from app.sources.client.http.read_only import SourceWriteRefused
from tests.support.read_only_census import (
    ClientCensus,
    assert_every_client_refuses_writes,
    read_body_offline,
)


@pytest.fixture(autouse=True)
def hourly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SHAREPOINT_PERMISSION_RESCAN_HOURS", raising=False)


async def confirmed_hours_ago(sp: SharePointConnector, hours: float) -> None:
    at = int(datetime.now(timezone.utc).timestamp() * 1000 - hours * 3_600_000)
    await sp.drive_delta_sync_point.update_sync_point(
        PERMISSION_RESCAN_SYNC_POINT_KEY, sync_point_data={"at": at, "keepOnFullSync": True}
    )


async def write(sp: SharePointConnector, plant: str) -> None:
    """A write sent the way the sp could send one, caught by its caller."""
    with contextlib.suppress(Exception):
        if plant == "graph_delete":
            await sp.client.drives.by_drive_id("d").items.by_drive_item_id("x").delete()
        elif plant == "graph_patch_through_the_probe":
            await sp._graph_probe(functools.partial(
                sp.client.drives.by_drive_id("d").items.by_drive_item_id("x").patch, DriveItem()))
        elif plant == "rest_post":
            async with sp._read_only.httpx_client() as client:
                await client.post("https://contoso.sharepoint.com/_api/web/lists", json={})
        elif plant == "batch_with_write":
            info = RequestInformation(Method.POST, "https://graph.microsoft.com/v1.0/$batch")
            info.set_stream_content(b'{"requests":[{"id":"1","method":"DELETE","url":"/drives/d/items/x"}]}',
                                    "application/json")
            await sp.client.request_adapter.send_primitive_async(info, "bytes", {})


PLANTS = ["graph_delete", "graph_patch_through_the_probe", "rest_post", "batch_with_write"]


@pytest.fixture
async def synced(connector, api, db) -> SharePointConnector:  # noqa: F811
    serve_eng_and_ops(api)
    await connector.run_sync()
    return connector


def is_open(db, group_id: str) -> bool:
    """Whether a stored site or library has a grant or inherits one."""
    return bool(db.record_groups[group_id].inherit_permissions or db.record_group_permissions.get(group_id))


def plant_in_run(sp: SharePointConnector, monkeypatch: pytest.MonkeyPatch, plant: str) -> None:
    original = sp._sync_site_content

    async def planted(group: object) -> None:
        await write(sp, plant)
        await original(group)

    monkeypatch.setattr(sp, "_sync_site_content", planted)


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
        await read_body_offline(await built.stream_record(db.records["i1"]), monkeypatch)
        assert census.aiohttp_sessions, "the file's download session was built and seen"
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
        before = dict(checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY))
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
    async def test_a_site_whose_libraries_cannot_be_listed_keeps_them_only_inside_the_bound(
        self, synced, api, db, hours: float, kept: bool  # noqa: F811
    ) -> None:
        api.on("GET", drive_path(OPS_ID), graph_error(503, "serviceNotAvailable"))
        await confirmed_hours_ago(synced, hours)

        with contextlib.suppress(SharePointSyncIncomplete):  # the run fails; what it keeps is the point
            await synced.run_sync()

        assert {f"{RECORD_GROUPS}/{OPS_DRIVE}", f"{RECORDS}/o1"} <= stored_nodes(db), "kept, not deleted"
        assert (is_open(db, OPS_DRIVE), db.inherit_edges["o1"]) == (kept, kept)
        assert is_open(db, OPS_ID), "the site's own access was read"

        serve_eng_and_ops(api)  # the libraries list again: their access comes back with them
        await synced.run_sync()
        assert is_open(db, OPS_DRIVE) and db.inherit_edges["o1"]

    @pytest.mark.parametrize(("hours", "kept"), [(1.5, True), (2.5, False)])
    async def test_a_failed_pages_listing_withdraws_the_pages_and_leaves_the_libraries_read(
        self, synced, api, db, hours: float, kept: bool  # noqa: F811
    ) -> None:
        assert db.inherit_edges["pg1"] is True
        api.on("GET", PAGES, graph_error(503, "serviceNotAvailable"))
        await confirmed_hours_ago(synced, hours)

        with contextlib.suppress(SharePointSyncIncomplete):
            await synced.run_sync()

        nodes = stored_nodes(db)
        assert {f"{RECORD_GROUPS}/{SITE_ID}", f"{RECORD_GROUPS}/{DRIVE_ID}", f"{RECORDS}/i1"} <= nodes
        assert db.inherit_edges["i1"] is True
        assert db.inherit_edges["pg1"] is kept
        assert db.record_permissions.get("pg1") == []

        serve_eng_and_ops(api)  # the pages list again: their access comes back with them
        await synced.run_sync()
        assert db.inherit_edges["pg1"] is True

    async def test_a_first_sync_whose_pages_cannot_be_listed_keeps_the_libraries_it_read(
        self, connector, api, db  # noqa: F811
    ) -> None:
        """No run confirmed anything yet, which counts as past the bound."""
        serve_eng_and_ops(api)
        api.on("GET", PAGES, graph_error(503, "serviceNotAvailable"))

        with contextlib.suppress(SharePointSyncIncomplete):
            await connector.run_sync()

        assert {f"{RECORD_GROUPS}/{SITE_ID}", f"{RECORD_GROUPS}/{DRIVE_ID}", f"{RECORDS}/i1"} <= stored_nodes(db)

    async def test_a_site_that_fails_at_its_pages_keeps_the_libraries_it_read(
        self, synced, db, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(synced, "_get_site_pages_scope", AsyncMock(side_effect=RuntimeError("store down")))
        await confirmed_hours_ago(synced, 2.5)

        with contextlib.suppress(SharePointSyncIncomplete):
            await synced.run_sync()

        assert {f"{RECORD_GROUPS}/{SITE_ID}", f"{RECORD_GROUPS}/{DRIVE_ID}", f"{RECORDS}/i1"} <= stored_nodes(db)
        assert db.inherit_edges["pg1"] is False

    async def test_a_site_that_fails_after_its_pages_were_stored_keeps_the_pages_it_read(
        self, synced, api, db, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        api.on("GET", PAGES, page([site_page("pg1", "Home"), site_page("pg2", "News")]))
        monkeypatch.setattr(synced, "_remove_deleted_pages", AsyncMock(side_effect=RuntimeError("store down")))
        await confirmed_hours_ago(synced, 2.5)

        with contextlib.suppress(SharePointSyncIncomplete):
            await synced.run_sync()

        assert (db.inherit_edges["pg1"], db.inherit_edges["pg-old"]) == (True, False)

    async def test_a_site_that_fails_at_a_library_withdraws_that_library(
        self, synced, db, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        original = synced._drive_root_id

        async def failing(drive_id: str) -> str | None:
            if drive_id == DRIVE_ID:
                raise RuntimeError("store down")
            return await original(drive_id)

        monkeypatch.setattr(synced, "_drive_root_id", failing)
        await confirmed_hours_ago(synced, 2.5)

        with contextlib.suppress(SharePointSyncIncomplete):
            await synced.run_sync()

        assert {f"{RECORD_GROUPS}/{DRIVE_ID}", f"{RECORDS}/i1", f"{RECORDS}/i2"} <= stored_nodes(db), "kept, not deleted"
        assert is_open(db, DRIVE_ID), "the library's own access was read"
        assert (db.inherit_edges["i1"], db.inherit_edges["i2"], db.inherit_edges["o1"]) == (False, False, True)

    async def test_a_library_whose_listing_fails_partway_keeps_the_access_of_the_items_it_read(
        self, synced, api, db  # noqa: F811
    ) -> None:
        delta_pages(api, {
            None: page([root_item(), file_item("i1", "plan.pdf")], next_link=delta_url("p2")),
            "p2": graph_error(503, "serviceNotAvailable"),
        })
        await confirmed_hours_ago(synced, 2.5)

        with contextlib.suppress(SharePointSyncIncomplete):
            await synced.run_sync()

        assert {f"{RECORDS}/i1", f"{RECORDS}/i2"} <= stored_nodes(db)
        assert (db.inherit_edges["i1"], db.inherit_edges["i2"]) == (True, False)

    async def test_a_confirmation_stamped_in_the_future_is_past_the_bound(self, synced, api, db) -> None:  # noqa: F811
        """Stamped by a clock 3 h fast, or read after the clock was set back: it proves nothing."""
        api.on("GET", "/v1.0/sites", page([]))
        api.on("GET", f"/v1.0/sites/{OPS_ID}", graph_error(503, "serviceNotAvailable"))
        await confirmed_hours_ago(synced, -3)

        with contextlib.suppress(SharePointSyncIncomplete):  # the run fails; what it keeps is the point
            await synced.run_sync()

        assert {f"{RECORD_GROUPS}/{OPS_ID}", f"{RECORD_GROUPS}/{OPS_DRIVE}", f"{RECORDS}/o1"} <= stored_nodes(db)
        assert (is_open(db, OPS_ID), is_open(db, OPS_DRIVE), db.inherit_edges["o1"]) == (False, False, False)
        assert db.inherit_edges["i1"] is True

    @pytest.mark.parametrize("status", [403, 404])
    async def test_a_site_whose_withdrawal_did_not_go_through_leaves_the_run_unconfirmed(
        self, synced, api, checkpoints, monkeypatch: pytest.MonkeyPatch, status: int  # noqa: F811
    ) -> None:
        """A chosen site answering 403 loses its access, one answering 404 is deleted; a store that refuses either
        write leaves its grants."""
        synced.config_service.config["filters"] = {"sync": {"values": {
            "site_ids": {"operator": "in", "value": [SITE_ID, OPS_ID], "type": "multiselect"},
        }}}
        api.on("GET", f"/v1.0/sites/{OPS_ID}", graph_error(status, "accessDenied"))
        await confirmed_hours_ago(synced, 1.5)
        before = checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"]
        db = synced.data_entities_processor
        write = db.on_new_record_groups

        async def refuse_ops(groups: list) -> None:
            if any(group.external_group_id == OPS_ID for group, _ in groups):
                raise RuntimeError("store refused")
            await write(groups)

        monkeypatch.setattr(db, "on_new_record_groups", refuse_ops)
        monkeypatch.setattr(db, "on_record_group_deleted", AsyncMock(return_value=False))

        with pytest.raises(SharePointSyncIncomplete):
            await synced.run_sync()

        assert checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"] == before


class TestALibraryTheListingLeftOutThatCannotBeProbed:
    """Ops's library listing comes back without its library, and Graph's read of that library fails."""

    @pytest.fixture
    def unprobed(self, api) -> None:  # noqa: F811
        api.on("GET", drive_path(OPS_ID), page([]))
        api.on("GET", f"/v1.0/drives/{OPS_DRIVE}", graph_error(503, "serviceNotAvailable"))

    async def test_it_confirms_nothing(self, synced, unprobed, checkpoints) -> None:
        await confirmed_hours_ago(synced, 1.5)
        before = checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"]

        await synced.run_sync()  # not a failed listing: the run completes and unlinks as before

        assert checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"] == before

    async def test_past_the_bound_it_loses_its_access_and_stays_stored(self, synced, unprobed, db) -> None:
        assert is_open(db, OPS_DRIVE) and db.inherit_edges["o1"]
        await confirmed_hours_ago(synced, 2.5)

        with contextlib.suppress(SharePointSyncIncomplete):
            await synced.run_sync()

        assert {f"{RECORD_GROUPS}/{OPS_DRIVE}", f"{RECORDS}/o1"} <= stored_nodes(db)
        assert (is_open(db, OPS_DRIVE), db.inherit_edges["o1"]) == (False, False)


class TestALibraryTheListingLeftOutThatGraphStillHas:
    async def test_it_is_read_like_a_listed_one(self, synced, api, db, checkpoints) -> None:  # noqa: F811
        """Kept without being read, its stored access would count as confirmed: o1's readers changed meanwhile."""
        api.on("GET", drive_path(OPS_ID), page([]))
        ids = {"listId": LIST_ID, "siteUrl": SITE_URL}
        api.on("GET", f"/v1.0/drives/{OPS_DRIVE}", {**drive_payload(OPS_DRIVE, "Ops Docs"), "sharePointIds": ids})
        # The answer to a library read is what the items' access is written from: o1 now has its own, with no reader.
        original = synced._drive_item_access

        async def own_access(item: object, *args: object) -> object:
            return (False, []) if item.id == "o1" else await original(item, *args)

        synced._drive_item_access = own_access
        await confirmed_hours_ago(synced, 1.5)
        before = checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"]

        await synced.run_sync()

        assert f"{RECORDS}/o1" in stored_nodes(db)
        assert db.inherit_edges["o1"] is False
        assert checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"] > before, "read, so confirmed"


class TestAFullListingCutShort:
    """The run stops after a page of a full listing that left i-old out. The next run goes on from that page, so it
    lists only i2 itself: i1 (on the page before) and i-old must still be read, or it would confirm them unread."""

    @pytest.fixture
    async def stopped(
        self, synced, api, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> SharePointConnector:
        monkeypatch.setattr(synced, "_report_missing_graph_permission", AsyncMock(return_value=False))
        api.on("GET", f"/v1.0/sites/{SITE_ID}/drives/{OPS_DRIVE}/root/delta", page([], delta_link=delta_url("o2", OPS_DRIVE)))
        first = page([root_item(), file_item("i1", "plan.pdf")], next_link=delta_url("p2"))
        last = page([file_item("i2", "budget.pdf")], delta_link=delta_url("d2"))
        stops: list[str] = []

        def delta(request: httpx.Request) -> httpx.Response:
            if api.query(request).get("token") is None:
                return json_response(first)
            if not stops:
                stops.append("p2")
                raise asyncio.CancelledError
            return json_response(last)

        api.on("GET", delta_path(), delta)
        # A full read made with the Graph permission granted is on record: a run without it lists everything anyway.
        await synced.drive_delta_sync_point.update_sync_point(GRAPH_PERMISSION_SYNC_POINT_KEY, sync_point_data={
            "missing": False, "fullReadAt": int(datetime.now(timezone.utc).timestamp() * 1000),
        })
        await synced._forget_library(SITE_ID, DRIVE_ID)  # this run lists the library in full
        await confirmed_hours_ago(synced, 0.5)
        with pytest.raises(asyncio.CancelledError):
            await synced.run_sync()
        api.requests.clear()
        return synced

    @staticmethod
    def listed_from(api: MicrosoftCloudStub) -> list[str | None]:  # noqa: F811
        return [api.query(request).get("token") for request in api.calls("GET", delta_path())]

    async def test_the_next_run_goes_on_and_reads_what_it_did_not_list_itself(
        self, stopped, api, db, checkpoints  # noqa: F811
    ) -> None:
        before = checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"]

        await stopped.run_sync()

        assert self.listed_from(api) == ["p2"], "it does not start again"
        for item_id in ("i1", "i-old"):
            assert api.calls("GET", f"/v1.0/drives/{DRIVE_ID}/items/{item_id}"), f"{item_id} is read"
        assert {f"{RECORDS}/i1", f"{RECORDS}/i2", f"{RECORDS}/i-old"} <= stored_nodes(db)
        assert checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"] > before, "all of it read, so confirmed"

    @pytest.mark.parametrize("item_id", ["i1", "i-old"])
    @pytest.mark.parametrize(("hours", "kept"), [(0.5, True), (2.5, False)])
    async def test_one_it_cannot_read_is_not_confirmed_and_loses_its_access_past_the_bound(
        self, stopped, api, db, checkpoints, item_id: str, hours: float, kept: bool  # noqa: F811
    ) -> None:
        assert db.inherit_edges[item_id] is True
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/{item_id}", graph_error(503, "serviceNotAvailable"))
        await confirmed_hours_ago(stopped, hours)
        before = checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"]

        with contextlib.suppress(SharePointSyncIncomplete):
            await stopped.run_sync()

        assert self.listed_from(api) == ["p2"]
        assert f"{RECORDS}/{item_id}" in stored_nodes(db), "only a 404 removes it"
        assert db.inherit_edges[item_id] is kept
        assert db.inherit_edges["i2"] is True
        assert checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"] == before

        api.requests.clear()
        with contextlib.suppress(SharePointSyncIncomplete):
            await stopped.run_sync()
        assert self.listed_from(api)[0] is None, "the next run lists the library in full"


class TestEntraGroupsPastTheBound:
    """Two Entra groups under their object ids: ``GROUP`` still exists, ``GONE`` was deleted since the last run."""

    GROUP, GONE = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
    ANA = ["ana@contoso.com"]

    @pytest.fixture
    async def grouped(self, connector, api, db) -> SharePointConnector:  # noqa: F811
        serve_eng_and_ops(api)
        for group_id in (self.GROUP, self.GONE):
            serve_group(api, group_id, [user_member("u1", "ana@contoso.com")])
        api.on("GET", "/v1.0/groups", page([{"id": i, "displayName": i} for i in (self.GROUP, self.GONE)]))
        await connector.run_sync()
        assert db.user_groups[self.GROUP] == db.user_groups[self.GONE] == self.ANA
        api.on("GET", "/v1.0/groups", page([{"id": self.GROUP, "displayName": "Eng"}]))
        api.on("GET", f"/v1.0/groups/{self.GONE}", graph_error(404, "Request_ResourceNotFound"))
        return connector

    @staticmethod
    async def run(sp: SharePointConnector, hours: float) -> None:
        await confirmed_hours_ago(sp, hours)
        with contextlib.suppress(SharePointSyncIncomplete):
            await sp.run_sync()

    @pytest.mark.parametrize(("hours", "members"), [(1.5, ANA), (2.5, [])])
    async def test_groups_that_cannot_be_enumerated_keep_their_members_only_inside_the_bound(
        self, grouped, api, db, hours: float, members: list[str]  # noqa: F811
    ) -> None:
        for path in (GROUPS_DELTA, "/v1.0/groups"):
            api.on("GET", path, graph_error(503, "serviceNotAvailable"))
        await self.run(grouped, hours)
        assert (db.user_groups[self.GROUP], db.user_groups[self.GONE]) == (members, members)

        # Listed again: every group is read, though no change of it is reported.
        api.on("GET", GROUPS_DELTA, page([], delta_link=groups_delta_url("D2")))
        api.on("GET", "/v1.0/groups", page([{"id": self.GROUP, "displayName": "Eng"}]))
        await self.run(grouped, hours + 0.1)
        assert db.user_groups[self.GROUP] == self.ANA

    @pytest.mark.parametrize(("hours", "gone"), [(1.5, ANA), (2.5, [])])
    async def test_past_the_bound_a_failed_change_read_withdraws_only_the_groups_no_longer_listed(
        self, grouped, api, db, hours: float, gone: list[str]  # noqa: F811
    ) -> None:
        """The other groups are each read, so a change-feed outage does not take their members' access."""
        api.on("GET", GROUPS_DELTA, graph_error(503, "serviceNotAvailable"))
        await self.run(grouped, hours)
        assert (db.user_groups[self.GROUP], db.user_groups[self.GONE]) == (self.ANA, gone)

    async def test_with_no_saved_position_a_deleted_group_is_looked_up(self, grouped, db, checkpoints) -> None:
        """No position was saved (its read failed on the run before), so no change read reports the deletion."""
        for key in [k for k in checkpoints.sync_points if k.endswith("organization/org-1")]:
            del checkpoints.sync_points[key]
        await self.run(grouped, 1.5)
        assert self.GONE not in db.user_groups and db.user_groups[self.GROUP] == self.ANA

    @pytest.mark.parametrize(("hours", "kept"), [(1.5, True), (2.5, False)])
    async def test_a_site_whose_groups_cannot_be_listed(self, grouped, api, db, hours: float, kept: bool) -> None:  # noqa: F811
        ops, eng = f"{OPS_ID}-6", f"{SITE_ID}-5"
        assert db.user_groups[ops] == db.user_groups[eng] == self.ANA
        api.on("GET", f"{OPS_REST}/sitegroups", graph_error(503, "serviceNotAvailable"))
        await self.run(grouped, hours)
        assert (db.user_groups[ops], db.user_groups[eng]) == (self.ANA if kept else [], self.ANA)

    @pytest.mark.parametrize(("hours", "kept"), [(1.5, True), (2.5, False)])
    async def test_groups_not_read_while_the_disabled_accounts_are_unknown(
        self, grouped, db, monkeypatch: pytest.MonkeyPatch, hours: float, kept: bool
    ) -> None:
        original = grouped._sync_users

        async def untrusted() -> None:
            await original()
            grouped._disabled_set_unknown = True

        monkeypatch.setattr(grouped, "_sync_users", untrusted)
        await self.run(grouped, hours)
        assert [db.user_groups[i] for i in (self.GROUP, f"{OPS_ID}-6")] == ([self.ANA] * 2 if kept else [[], []])


class TestARecordTheListingLeftOutThatCannotBeProbed:
    """A complete listing leaves out a stored page or file, and Graph's read of it fails: it is kept, unread."""

    async def test_a_page_confirms_nothing(self, synced, api, checkpoints) -> None:  # noqa: F811
        api.on("GET", PAGES, page([site_page("pg1", "Home"), site_page("pg2", "News")]))
        api.on("GET", f"{PAGES}/pg-old", graph_error(503, "serviceNotAvailable"))
        await confirmed_hours_ago(synced, 1.5)
        before = checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"]

        await synced.run_sync()  # not a failed listing: the run completes and unlinks as before

        assert checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"] == before

    async def test_a_file_confirms_nothing(self, synced, api, checkpoints) -> None:  # noqa: F811
        delta_pages(api, {None: page([root_item(), file_item("i1", "plan.pdf"), file_item("i2", "budget.pdf")],
                                     delta_link=delta_url("d2"))})
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/i-old", graph_error(503, "serviceNotAvailable"))
        await confirmed_hours_ago(synced, 1.5)
        before = checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"]

        await synced.run_sync()  # not a failed listing: the run completes and unlinks as before

        assert checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"] == before


    @pytest.mark.parametrize(("hours", "kept"), [(1.5, True), (2.5, False)])
    @pytest.mark.parametrize("left_out", ["page", "file"])
    async def test_it_keeps_its_access_only_inside_the_bound_and_has_it_back_once_read(
        self, synced, api, db, left_out: str, hours: float, kept: bool  # noqa: F811
    ) -> None:
        if left_out == "page":
            external_id, probe, item = "pg1", f"{PAGES}/pg1", site_page("pg1", "Home")
            api.on("GET", PAGES, page([site_page("pg2", "News")]))
        else:
            external_id, probe, item = "i1", f"/v1.0/drives/{DRIVE_ID}/items/i1", file_item("i1", "plan.pdf")
            delta_pages(api, {None: page([root_item(), file_item("i2", "budget.pdf")], delta_link=delta_url("d2"))})
        assert db.inherit_edges[external_id] is True
        api.on("GET", probe, graph_error(503, "serviceNotAvailable"))
        await confirmed_hours_ago(synced, hours)

        await synced.run_sync()

        assert f"{RECORDS}/{external_id}" in stored_nodes(db), "kept, not deleted"
        assert db.inherit_edges[external_id] is kept
        assert db.inherit_edges["i2"] is True

        # Still left out of the listing, and read again: its access follows the source.
        api.on("GET", probe, item)
        await synced.run_sync()
        assert db.inherit_edges[external_id] is True

    @pytest.mark.parametrize(("hours", "kept"), [(1.5, True), (2.5, False)])
    async def test_a_listed_file_the_run_could_not_process_keeps_its_access_only_inside_the_bound(
        self, synced, db, monkeypatch: pytest.MonkeyPatch, hours: float, kept: bool
    ) -> None:
        original = synced._process_drive_item

        async def failing(item: object, *args: object, **kwargs: object) -> object:
            if item.id == "i1":
                raise RuntimeError("not mapped")
            return await original(item, *args, **kwargs)

        monkeypatch.setattr(synced, "_process_drive_item", failing)
        await confirmed_hours_ago(synced, hours)

        with contextlib.suppress(SharePointSyncIncomplete):
            await synced.run_sync()

        assert db.inherit_edges["i1"] is kept
        assert db.inherit_edges["i2"] is True

    async def test_a_file_not_read_again_keeps_the_next_runs_unconfirmed_until_it_is(
        self, synced, api, checkpoints, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        """With Graph reporting sharing changes, a run after a full listing reads delta only. A token saved past a
        left-out file whose read failed would let that run confirm every permission without reading the file."""
        monkeypatch.setattr(synced, "_report_missing_graph_permission", AsyncMock(return_value=False))
        delta_pages(api, {
            None: page([root_item(), file_item("i1", "plan.pdf"), file_item("i2", "budget.pdf")],
                       delta_link=delta_url("d2")),
            "d2": page([], delta_link=delta_url("d3")),
        })
        # Ops's changes, read by its token
        api.on("GET", f"/v1.0/sites/{SITE_ID}/drives/{OPS_DRIVE}/root/delta", page([], delta_link=delta_url("o2", OPS_DRIVE)))
        probe = f"/v1.0/drives/{DRIVE_ID}/items/i-old"
        api.on("GET", probe, graph_error(503, "serviceNotAvailable"))
        await synced._forget_library(SITE_ID, DRIVE_ID)  # this run lists the library in full
        await confirmed_hours_ago(synced, 0.5)
        before = checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"]

        await synced.run_sync()
        first = len(api.calls("GET", probe))
        await synced.run_sync()

        assert first and len(api.calls("GET", probe)) > first, "the second run reads the file again"
        assert checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"] == before


class TestAReindexAppliesWhatItReads:
    """A reindex writes a file's or a page's permissions as the sync does: replaced, never only added to. Past the
    bound one it cannot read loses its access; inside the bound it keeps what is stored."""

    @pytest.mark.parametrize(("hours", "withdrawn"), [(1.5, False), (2.5, True)])
    async def test_an_unchanged_file_whose_permissions_cannot_be_read(
        self, synced, db, monkeypatch: pytest.MonkeyPatch, hours: float, withdrawn: bool
    ) -> None:
        assert db.inherit_edges["i1"] is True
        await confirmed_hours_ago(synced, hours)
        monkeypatch.setattr(synced, "_drive_item_access", AsyncMock(return_value=None))

        await synced.reindex_records([db.records["i1"]])

        assert db.inherit_edges["i1"] is not withdrawn
        assert any(r.external_record_id == "i1" for r, _ in db.permission_updates) is withdrawn

    async def test_an_edited_file_has_its_grants_replaced(
        self, synced, api, db, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        """The reindex's own write (on_new_records) only adds grants, so one revoked at the source would stay."""
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/i1", file_item("i1", "plan.pdf", etag="e2", xor="h2"))
        await confirmed_hours_ago(synced, 2.5)
        monkeypatch.setattr(synced, "_drive_item_access", AsyncMock(return_value=None))
        db.permission_updates.clear()

        await synced.reindex_records([db.records["i1"]])

        assert [(r.external_record_id, r.inherit_permissions, grants) for r, grants in db.permission_updates] == [
            ("i1", False, [])
        ]

    @pytest.mark.parametrize(("hours", "withdrawn"), [(1.5, False), (2.5, True)])
    async def test_an_edited_page_whose_permissions_cannot_be_read(
        self, synced, api, db, monkeypatch: pytest.MonkeyPatch, hours: float, withdrawn: bool  # noqa: F811
    ) -> None:
        api.on("GET", f"{PAGES}/pg1", site_page("pg1", "Home", etag="pe2"))
        await confirmed_hours_ago(synced, hours)
        monkeypatch.setattr(synced, "_get_page_access", AsyncMock(return_value=None))
        monkeypatch.setattr(synced, "_get_page_permissions", AsyncMock(return_value=[]))
        db.permission_updates.clear()

        await synced.reindex_records([db.records["pg1"]])

        assert [(r.external_record_id, r.inherit_permissions) for r, _ in db.permission_updates] == (
            [("pg1", False)] if withdrawn else []
        )


class TestAReindexJudgesFreshnessItself:
    @pytest.mark.parametrize(("hours", "left_over", "stale"), [(0.5, True, False), (2.5, False, True)])
    async def test_it_reads_the_stored_confirmation_not_the_last_run_s_flag(
        self, synced, db, monkeypatch: pytest.MonkeyPatch, hours: float, left_over: bool, stale: bool
    ) -> None:
        await confirmed_hours_ago(synced, hours)
        synced._permissions_stale = left_over
        seen: list[bool] = []
        original = synced._check_and_fetch_updated_record

        async def spy(*args: object, **kwargs: object) -> object:
            seen.append(synced._permissions_stale)
            return await original(*args, **kwargs)

        monkeypatch.setattr(synced, "_check_and_fetch_updated_record", spy)

        await synced.reindex_records([db.records["i1"]])

        assert seen == [stale]


@pytest.mark.timeout(120)  # five full runs each
class TestAGroupRefusedPastTheGrace:
    """A group whose membership Microsoft hides (a 403 on its member read, which needs Member.Read.Hidden) is withdrawn
    once refused past the grace, and its owner is told once. From then on it is settled: it does not keep every later run
    from confirming the permissions it read. Until the owner has been told it still counts as a part the run could not read."""

    async def test_a_hidden_membership_group_lets_the_run_confirm_once_withdrawn_and_told(
        self, connector, api, db, checkpoints  # noqa: F811
    ) -> None:
        serve_eng_and_ops(api)
        api.on("GET", "/v1.0/groups/g-old", {"id": "g-old", "displayName": "Old"})  # read again each sync once closed
        api.on("GET", "/v1.0/groups/g-old/transitiveMembers", graph_error(403, "Authorization_RequestDenied"))
        confirmed = []
        for _ in range(UNCONFIRMED_SYNCS_BEFORE_CLOSE + 2):
            # Past the interval, inside the bound: a run that read every part would confirm.
            await confirmed_hours_ago(connector, 1.5)
            before = checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"]
            with contextlib.suppress(SharePointSyncIncomplete):
                await connector.run_sync()
            confirmed.append(checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"] > before)

        n = UNCONFIRMED_SYNCS_BEFORE_CLOSE
        # Within the grace, and on the run that closes it while its notice is still owed, the run confirms nothing.
        assert confirmed[:n] == [False] * n
        # Withdrawn and told: the next runs confirm, and the group stays withdrawn.
        assert confirmed[n:] == [True, True]
        closes = [m for m in connector._notification_service.sent if "groups Microsoft would not list" in m["title"]]
        assert len(closes) == 1, "the owner is told once"
        assert db.user_groups["g-old"] == []

    async def test_any_other_unread_group_keeps_the_run_from_confirming(
        self, connector, api, db, checkpoints  # noqa: F811
    ) -> None:
        serve_eng_and_ops(api)
        def reset(request: object) -> object:
            raise httpx.ConnectError("reset")  # never reached Microsoft: kept and not counted, so never settled

        api.on("GET", "/v1.0/groups/g-old/transitiveMembers", reset)
        for _ in range(UNCONFIRMED_SYNCS_BEFORE_CLOSE + 2):
            await confirmed_hours_ago(connector, 1.5)
            before = checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"]
            with contextlib.suppress(SharePointSyncIncomplete):
                await connector.run_sync()
            assert checkpoints.values_for(PERMISSION_RESCAN_SYNC_POINT_KEY)["at"] == before


# The Graph permission and the proof of a granted full read, through whole runs ----------------------------------------

def _serve_unchanged(api) -> None:  # noqa: F811
    """A full listing once, then delta tokens that report nothing."""
    serve_eng_and_ops(api)
    full = page([root_item(), file_item("i1", "plan.pdf"), file_item("i2", "budget.pdf")], delta_link=delta_url("d1"))
    delta_pages(api, {None: full, **{f"d{i}": page([], delta_link=delta_url(f"d{i + 1}")) for i in range(1, 12)}})
    api.on("GET", f"/v1.0/sites/{SITE_ID}/drives/{OPS_DRIVE}/root/delta", page([], delta_link=delta_url("o2", OPS_DRIVE)))


def _graph_permission(monkeypatch: pytest.MonkeyPatch, state: dict) -> None:
    async def check(_credential: object) -> bool | None:
        return state["missing"]

    monkeypatch.setattr(sharepoint_connector, "graph_sites_fullcontrol_missing", check)


def _refuse(checkpoints, suffixes: set[str], times: int) -> None:
    """The store refuses the next ``times`` writes to keys ending in one of ``suffixes``."""
    update = checkpoints.update_sync_point
    left = {"n": times}

    async def refusing(key: str, data: dict) -> None:
        if left["n"] and any(key.endswith(s) for s in suffixes):
            left["n"] -= 1
            raise RuntimeError("store refused")
        await update(key, data)

    checkpoints.update_sync_point = refusing


@pytest.mark.timeout(240)
class TestTheGrantedFullReadProof:
    async def test_an_upgraded_connector_reads_in_full_once_then_trusts_delta(
        self, connector, api, checkpoints, monkeypatch  # noqa: F811
    ) -> None:
        _serve_unchanged(api)
        _graph_permission(monkeypatch, {"missing": False})
        # An older build's state: the model current, a granted marker with no proof
        await checkpoints.update_sync_point(connector.drive_delta_sync_point._get_full_sync_point_key(
            PERMISSION_MODEL_SYNC_POINT_KEY), {"version": PERMISSION_MODEL_VERSION})
        await checkpoints.update_sync_point(connector.drive_delta_sync_point._get_full_sync_point_key(
            GRAPH_PERMISSION_SYNC_POINT_KEY), {"missing": False, "told": True})
        await connector.run_sync()
        assert connector._rewrite_all_items is True
        marker = checkpoints.values_for(GRAPH_PERMISSION_SYNC_POINT_KEY)
        assert marker["missing"] is False and isinstance(marker.get("fullReadAt"), int), marker
        await connector.run_sync()
        assert connector._rewrite_all_items is False, "the proof is saved: delta is trusted"

    async def test_a_full_read_without_the_permission_saves_no_proof_and_a_grant_reads_all(
        self, connector, api, checkpoints, monkeypatch  # noqa: F811
    ) -> None:
        """run_sync passes the run's own Graph check: a complete full read made while the permission is missing
        leaves no proof, so the run after a grant reads every item once."""
        _serve_unchanged(api)
        state = {"missing": True}
        _graph_permission(monkeypatch, state)
        await connector.run_sync()
        assert connector._rewrite_all_items is True
        marker = checkpoints.values_for(GRAPH_PERMISSION_SYNC_POINT_KEY)
        assert marker["missing"] is True and marker.get("fullReadAt") is None, marker
        state["missing"] = False
        await connector.run_sync()
        assert connector._rewrite_all_items is True, "the grant reads every item once"
        await connector.run_sync()
        assert connector._rewrite_all_items is False, "then that full read's proof lets delta be trusted"

    @pytest.mark.parametrize("refused", [
        pytest.param({GRAPH_PERMISSION_SYNC_POINT_KEY}, id="marker"),
        pytest.param({GRAPH_PERMISSION_SYNC_POINT_KEY, PERMISSION_MODEL_SYNC_POINT_KEY}, id="marker-and-model"),
    ])
    async def test_a_loss_whose_writes_were_refused_still_reads_everything_after_a_grant(
        self, refused: set[str], connector, api, checkpoints, monkeypatch  # noqa: F811
    ) -> None:
        """The run that finds the permission missing has its first writes refused, and the store is back later in
        that run. A sharing change after it, while still missing (delta never reports it), then the grant."""
        _serve_unchanged(api)
        state = {"missing": False}
        _graph_permission(monkeypatch, state)
        await connector.run_sync()
        await connector.run_sync()
        assert connector._rewrite_all_items is False
        state["missing"] = True
        _refuse(checkpoints, refused, times=len(refused))
        await connector.run_sync()
        state["missing"] = False
        await connector.run_sync()
        assert connector._rewrite_all_items is True, (
            f"delta trusted after the grant: {checkpoints.values_for(GRAPH_PERMISSION_SYNC_POINT_KEY)}")

