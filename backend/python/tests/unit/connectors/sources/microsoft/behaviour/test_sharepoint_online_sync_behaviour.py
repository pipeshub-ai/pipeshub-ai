"""SharePoint Online connector, driven over a fake Microsoft 365 tenant.

The connector, the Graph SDK client with its retry middleware, and the Azure
client-secret credential are real. Every HTTP request (Graph, the token
endpoint and SharePoint's REST API) is answered by an in-memory stub, and our
databases are in-memory fakes.
"""

import asyncio
import json
import logging
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from azure.core.exceptions import ClientAuthenticationError, ServiceRequestError
from azure.identity.aio import ClientSecretCredential
from kiota_serialization_json.json_parse_node_factory import JsonParseNodeFactory
from ms_graph_fakes import (
    GRAPH,
    FakeCheckpointStore,
    FakeRecordsDb,
    MicrosoftCloudStub,
    bearer,
    graph_error,
    graph_retry_skipped,
    json_response,
    page,
)
from msgraph import GraphServiceClient
from msgraph.generated.models.list_item import ListItem
from msgraph.generated.models.o_data_errors.o_data_error import ODataError
from sharepoint_behaviour_fakes import (
    DRIVE_ID,
    LIBRARY_REST,
    LIST_ID,
    MODULE,
    NO_DRAFTS,
    ROOT_ITEM_ID,
    SITE_ID,
    SITE_PAGES_REST,
    SITE_URL,
    SP_HOST,
    deleted_item,
    delta_path,
    delta_url,
    drive_path,
    drive_payload,
    file_item,
    group_grant,
    guid_etag,
    left_out,
    link_grant,
    m365_grant,
    page_library_item,
    permission_level,
    ready_connector,
    rest_body,
    rest_results,
    role_assignment,
    root_item,
    route_sharepoint_http,
    serve_item,
    serve_library_permissions,
    serve_page_library,
    serve_site_pages_permissions,
    site_group_grant,
    site_payload,
    site_record_group,
    sp_group,
    sp_user,
    user_grant,
)

from app.config.constants.arangodb import AppStatus, CollectionNames, ProgressStatus
from app.connectors.core.base.connector.connector_service import ConnectorInitError
from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.full_sync_coverage import FullSyncSeen
from app.connectors.core.sync.sync_runner import run_sync_task
from app.connectors.sources.microsoft.sharepoint_online.connector import (
    SharePointConnector,
    SharePointRecordType,
)
from app.connectors.sources.microsoft.sharepoint_online.container_tracker import (
    ContainerTracker,
)
from app.connectors.sources.microsoft.sharepoint_online.sync_health import (
    SharePointSyncIncomplete,
)
from app.models.entities import (
    FileRecord,
    RecordGroup,
    RecordGroupType,
    SharePointPageRecord,
    SourcePerson,
)
from app.models.permission import EntityType, PermissionType
from app.utils.user_errors import CONNECTOR_OFF

GROUPS_DELTA = "/v1.0/groups/delta"
PAGES = f"/v1.0/sites/{SITE_ID}/pages"


@pytest.fixture
def api(cloud: MicrosoftCloudStub, monkeypatch: pytest.MonkeyPatch) -> MicrosoftCloudStub:
    route_sharepoint_http(monkeypatch, cloud)
    cloud.on("GET", drive_path(), page([drive_payload()]))
    cloud.on("GET", f"/v1.0/drives/{DRIVE_ID}/root", root_item())
    cloud.on("GET", PAGES, page([]))
    # A library and a Site Pages list whose permissions can be read and where nothing is unique.
    serve_library_permissions(cloud)
    serve_site_pages_permissions(cloud)
    return cloud


@pytest.fixture
async def connector(api: MicrosoftCloudStub, db: FakeRecordsDb, checkpoints: FakeCheckpointStore) -> SharePointConnector:
    return await ready_connector(api, db, checkpoints)


def delta_pages(api, pages_by_token: dict) -> None:
    """Serve the drive delta by its ``token`` query value (None for the first call)."""

    def handler(request: httpx.Request) -> httpx.Response:
        answer = pages_by_token[api.query(request).get("token")]
        return answer if isinstance(answer, httpx.Response) else json_response(answer)

    api.on("GET", delta_path(), handler)


def stored_link(checkpoints) -> dict:
    return checkpoints.values_for(f"{SITE_ID}/{DRIVE_ID}") or {}


async def sync_site(connector) -> None:
    await connector._sync_site_content(site_record_group(connector))


def seed_file(db, connector, item_id: str, name: str, *, etag: str = "e1", xor: str = "h1", permissions=None) -> FileRecord:
    record = FileRecord(
        id=f"rec-{item_id}", record_name=name, record_type="FILE", record_group_type=RecordGroupType.DRIVE,
        external_record_id=item_id, external_revision_id=etag, version=0, origin="CONNECTOR",
        connector_name=connector.connector_name, connector_id=connector.connector_id,
        is_file=True, extension=name.rsplit(".", 1)[-1], quick_xor_hash=xor, size_in_bytes=1,
        # Where a stored file at the top of the library hangs: under the library's root folder record.
        parent_external_record_id=f"{DRIVE_ID}:root:{ROOT_ITEM_ID}",
    )
    db.seed_record(record, permissions)
    return record


class TestClientAndTokens:
    async def test_the_sdk_and_credential_are_real_and_every_request_carries_a_token(self, connector, api) -> None:
        assert type(connector.client) is GraphServiceClient
        assert type(connector.credential) is ClientSecretCredential
        assert not isinstance(sys.modules["msgraph"], MagicMock)
        assert not isinstance(sys.modules["kiota_http"], MagicMock)

        await connector._get_all_sites()

        graph = api.graph_calls()
        assert graph and all(bearer(r).startswith("Bearer fake-graph-token-") for r in graph)
        scopes = {form.get("scope") for form in api.token_requests()}
        assert "https://graph.microsoft.com/.default" in scopes
        assert f"https://{SP_HOST}/.default" in scopes, "SharePoint REST needs its own token"

    async def test_rejected_client_secret_stops_setup_with_a_clear_error(self, api, db, checkpoints) -> None:
        api.token_failure = json_response(
            {"error": "invalid_client", "error_description": "AADSTS7000215: Invalid client secret provided."}, status=401
        )
        with pytest.raises(ConnectorInitError, match=r"AADSTS7000215.*client secret is wrong"):
            await ready_connector(api, db, checkpoints)
        assert api.graph_calls() == []


class TestSignInAway:
    """Microsoft's sign-in cannot be reached for a moment while every token the connector holds has run out."""

    @pytest.fixture
    async def expired(self, connector, api, monkeypatch) -> SharePointConnector:
        async def no_wait(*_: object, **__: object) -> None:
            return None

        # The library's own waits between its tries; nothing else of it is touched.
        monkeypatch.setattr("azure.core.pipeline.policies._retry_async.AsyncRetryPolicy.sleep", no_wait)
        api.token_lifetime_s = 0
        connector.credential._client._cache = connector.credential._client._cae_cache = None
        return connector

    @staticmethod
    def away(api) -> None:
        api.token_failure = json_response({"error": "temporarily_unavailable"}, status=503)

    @staticmethod
    def back(api) -> None:
        api.token_failure = None

    async def test_the_connector_goes_on_by_itself_once_the_sign_in_is_back(self, expired, api) -> None:
        self.away(api)
        with pytest.raises(ClientAuthenticationError):
            await expired._reinitialize_credential_if_needed()

        self.back(api)
        await expired._reinitialize_credential_if_needed()

        assert await expired._list_site_drives(SITE_ID), "Graph is read again"
        assert await expired._get_sharepoint_access_token()

    async def test_a_credential_that_was_closed_is_replaced_with_its_graph_client(self, expired, api) -> None:
        await expired.credential.close()

        await expired._reinitialize_credential_if_needed()

        assert await expired._list_site_drives(SITE_ID)
        assert expired.msgraph_client.client is expired.client

    async def test_a_run_waiting_for_its_token_still_gets_it_when_an_opened_file_replaces_the_credential(
        self, expired, api
    ) -> None:
        """aiohttp forgets who waits for an answer when its session is closed: the run would wait for ever."""
        asked, answer = expired.credential, asyncio.Event()
        first = iter([answer.wait])

        async def get_token(*_: str, **__: object) -> None:
            wait = next(first, None)
            if wait is None:
                raise ServiceRequestError("refused")  # the opened file's request
            await wait()

        asked.get_token, asked.close = get_token, AsyncMock()
        run = asyncio.ensure_future(expired._reinitialize_credential_if_needed())
        await asyncio.sleep(0)

        await expired._reinitialize_credential_if_needed()

        assert expired.credential is not asked
        asked.close.assert_not_awaited()
        answer.set()
        await asyncio.wait_for(run, 5)
        assert await expired._list_site_drives(SITE_ID)

    async def test_a_listing_begun_with_the_replaced_client_reads_its_next_page(self, expired, api) -> None:
        builder = expired.client.sites.by_site_id(SITE_ID).drives
        begun_with = expired.credential
        begun_with.get_token, ask = AsyncMock(side_effect=ServiceRequestError("refused")), begun_with.get_token

        await expired._reinitialize_credential_if_needed()
        begun_with.get_token = ask

        assert expired.credential is not begun_with
        assert (await builder.get()).value

    async def test_files_opened_at_the_same_time_put_in_one_new_credential(self, expired, api, monkeypatch) -> None:
        built = []

        async def after_a_moment(*_: str, **__: object) -> None:
            await asyncio.sleep(0)

        async def refused_after_a_moment(*_: str, **__: object) -> None:
            await asyncio.sleep(0)
            raise ServiceRequestError("refused")

        def build(**_: str) -> SimpleNamespace:
            built.append(SimpleNamespace(get_token=after_a_moment, close=AsyncMock()))
            return built[-1]

        monkeypatch.setattr(f"{MODULE}.ClientSecretCredential", build)
        expired.credential.get_token = refused_after_a_moment

        await asyncio.gather(*(expired._reinitialize_credential_if_needed() for _ in range(3)))

        assert len(built) == 3 and expired.credential in built
        assert [c.close.await_count for c in built] == [int(c is not expired.credential) for c in built]

    async def test_the_connector_closes_the_credential_it_replaced(self, expired) -> None:
        replaced = expired.credential
        replaced.get_token, replaced.close = AsyncMock(side_effect=ServiceRequestError("refused")), AsyncMock()
        await expired._reinitialize_credential_if_needed()
        current = expired.credential
        current.close = AsyncMock()
        replaced.close.assert_not_awaited()

        await expired.cleanup()

        replaced.close.assert_awaited_once()
        current.close.assert_awaited_once()

    async def test_no_more_than_one_replaced_credential_stays_open(self, expired) -> None:
        credentials = []
        for _ in range(3):
            credentials.append(expired.credential)
            expired.credential.get_token = AsyncMock(side_effect=ServiceRequestError("refused"))
            expired.credential.close = AsyncMock()
            await expired._reinitialize_credential_if_needed()

        assert [c.close.await_count for c in credentials] == [1, 1, 0]


class TestSiteDiscovery:
    async def test_all_pages_of_sites_are_discovered_and_personal_sites_are_left_out(self, connector, api) -> None:
        other = f"{SP_HOST},{'3' * 32},{'4' * 32}"
        mysite = f"contoso-my.sharepoint.com,{'5' * 32},{'6' * 32}"
        api.on("GET", "/v1.0/sites", [
            page([site_payload(mysite, "https://contoso-my.sharepoint.com/personal/ana", "ana")],
                 next_link=f"{GRAPH}/sites?$skiptoken=2"),
            page([site_payload(other, f"https://{SP_HOST}/sites/ops", "ops")]),
        ])

        sites = await connector._get_all_sites()

        assert sorted(s.id for s in sites) == sorted([SITE_ID, other])
        assert connector.site_cache[other].site_url == f"https://{SP_HOST}/sites/ops"

    async def test_sharepoint_embedded_containers_are_left_out(self, connector, api) -> None:
        """Graph's site search lists them, and the app can't read them (403 on a live tenant)."""
        container = f"{SP_HOST},{'7' * 32},{'8' * 32}"
        api.on("GET", "/v1.0/sites", page([site_payload(container, f"https://{SP_HOST}/contentstorage/x8FNO-xtsk", "loop")]))
        api.on("GET", f"/v1.0/sites/{container}/sites", graph_error(403, "accessDenied"))
        api.on("GET", f"/v1.0/sites/{SITE_ID}/sites", page([]))

        sites = await connector._get_all_sites()

        assert [s.id for s in sites] == [SITE_ID]
        assert connector._health.complete, "a container is not a part of SharePoint the run failed to read"


class TestDriveDelta:
    async def test_first_sync_reads_every_delta_page_and_saves_the_delta_link(self, connector, api, db, checkpoints) -> None:
        delta_pages(api, {
            None: page([root_item(), file_item("i1", "plan.pdf")], next_link=delta_url("p2")),
            "p2": page([file_item("i2", "budget.pdf")], delta_link=delta_url("d1")),
        })
        serve_item(api, "i1", [])
        serve_item(api, "i2", [])

        await sync_site(connector)

        assert {r.record_name for r in db.records.values()} == {"root", "plan.pdf", "budget.pdf"}
        assert stored_link(checkpoints) == {**stored_link(checkpoints), "deltaLink": delta_url("d1"), "nextLink": None}
        plan = db.by_name("plan.pdf")
        assert plan.signed_url is None, "a download URL is a credential for an hour; it is read when the file is opened"
        assert plan.parent_external_record_id == f"{DRIVE_ID}:root:{ROOT_ITEM_ID}"
        assert db.records[f"{DRIVE_ID}:root:{ROOT_ITEM_ID}"].is_file is False

    async def test_next_sync_starts_from_the_saved_delta_link(self, connector, api, db, checkpoints) -> None:
        delta_pages(api, {
            None: page([file_item("i1", "plan.pdf")], delta_link=delta_url("d1")),
            "d1": page([file_item("i2", "new.pdf")], delta_link=delta_url("d2")),
        })
        serve_item(api, "i1", [])
        serve_item(api, "i2", [])

        await sync_site(connector)
        await sync_site(connector)

        tokens = [api.query(r).get("token") for r in api.calls("GET", delta_path())]
        assert tokens == [None, "d1"]
        assert stored_link(checkpoints)["deltaLink"] == delta_url("d2")
        assert set(db.records) == {"i1", "i2"}

    async def test_deleted_items_are_removed(self, connector, api, db, checkpoints) -> None:
        seed_file(db, connector, "gone", "old.pdf")
        delta_pages(api, {None: page([deleted_item("gone")], delta_link=delta_url("d1"))})

        await sync_site(connector)

        assert db.deleted == ["rec-gone"]
        assert "gone" not in db.records

    async def test_an_edited_file_is_updated_in_place_with_fresh_permissions(self, connector, api, db) -> None:
        seed_file(db, connector, "i1", "plan.pdf", etag="e1", xor="h1", permissions=["copied-from-folder"])
        delta_pages(api, {None: page([file_item("i1", "plan-v2.pdf", etag="e2", xor="h2")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [user_grant("u1", "ana@contoso.com", "write")])

        await sync_site(connector)

        assert [(r.external_record_id, r.record_name) for r in db.content_updates] == [("i1", "plan-v2.pdf")]
        assert db.metadata_updates == [], "one write stores the new name and asks for indexing"
        assert db.records["i1"].id == "rec-i1", "the stored record keeps its id"
        (record, perms), = db.permission_updates
        # The file inherits: it reaches its folder's grants through inheritance and stores none of its own,
        # so a grant later removed from the folder is gone for the file too.
        assert record.inherit_permissions is True and perms == []

    @pytest.mark.parametrize("edited", ["file", "page"])
    async def test_an_edit_whose_index_request_is_refused_is_asked_for_again(self, connector, api, db, edited, monkeypatch) -> None:
        """Nothing before that request may store the new version: the next run would take the edit for done."""
        serve_site(api)
        await connector._get_all_sites()
        delta_pages(api, {None: page([root_item(), file_item("i1", "plan.pdf")], delta_link=delta_url("d1")),
                          "d1": page([], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])
        api.on("GET", PAGES, page([site_page("pg1", "Home")]))
        await sync_site(connector)
        if edited == "file":
            changed = file_item("i1", "plan.pdf", etag="e2", xor="h2")
            delta_pages(api, {"d1": page([changed], delta_link=delta_url("d2"))})
        else:
            api.on("GET", PAGES, page([site_page("pg1", "Home", etag="pe2")]))
        ask, refused = db.on_record_content_update, []

        async def refuse_once(record: Any) -> None:  # noqa: ANN401
            if not refused:
                refused.append(record.external_record_id)
                raise RuntimeError("the broker refused the message")
            await ask(record)

        monkeypatch.setattr(db, "on_record_content_update", refuse_once)
        with pytest.raises(RuntimeError, match="the broker refused"):
            await sync_site(connector)

        await sync_site(connector)

        assert [r.external_record_id for r in db.content_updates] == refused == ["i1" if edited == "file" else "pg1"]

    @pytest.mark.parametrize("edited", ["file", "page"])
    async def test_what_is_closed_and_edited_in_one_hour_loses_its_readers_before_its_new_text_is_announced(
        self, connector, api, db, edited, monkeypatch
    ) -> None:
        """A run that dies in between may leave the old text to the new readers, never the new text to the old ones."""
        connector._site_groups_read.add(SITE_ID)  # A run lists the site's groups before it builds any grant.
        serve_site(api)
        await connector._get_all_sites()
        only_ana = role_assignment(sp_user(11, "ana@contoso.com"), "Full Control")
        if edited == "file":
            item_id = "i1"
            seed_file(db, connector, item_id, "plan.pdf", permissions=["bo-reads"])
            serve_library_permissions(api, unique_items=((7, ADMIN_FOLDER_ID),))
            api.on("GET", f"{LIBRARY_REST}/items(7)/roleassignments", rest_results(only_ana))
            serve_item(api, item_id, [])
            closed = file_item(item_id, "plan.pdf", etag=guid_etag(ADMIN_FOLDER_ID, 2), xor="h2")
            delta_pages(api, {None: page([closed], delta_link=delta_url("d1"))})
        else:
            item_id = SECRET_PAGE_ID
            seed_page(db, connector, item_id, "Secret", etag="pe1", permissions=["bo-reads"])
            serve_site_pages_permissions(api, unique_items=((4, item_id),), role_assignments_by_item={4: (only_ana,)})
            api.on("GET", PAGES, page([site_page(item_id, "Secret", etag="pe2")]))
            serve_empty_delta(api)
        stored = db.records[item_id]

        async def dies(_: Any) -> None:  # noqa: ANN401
            raise RuntimeError("the run died before the new text was written")

        monkeypatch.setattr(db, "on_record_content_update", dies)
        with pytest.raises(RuntimeError, match="the run died"):
            await sync_site(connector)

        assert "bo-reads" not in db.record_permissions[item_id]
        assert mapped(db.record_permissions[item_id]) == {(EntityType.USER, "11", PermissionType.OWNER)}
        assert db.records[item_id] is stored, "the next run still sees the edit"

    async def test_a_file_seen_again_unchanged_is_not_reindexed(self, connector, api, db) -> None:
        seed_file(db, connector, "i1", "plan.pdf", etag="e1", xor="h1")
        delta_pages(api, {None: page([file_item("i1", "plan.pdf", etag="e1", xor="h1")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])

        await sync_site(connector)

        assert db.content_updates == []
        assert db.metadata_updates == []

    async def test_a_renamed_file_is_a_metadata_update_not_a_reindex(self, connector, api, db) -> None:
        seed_file(db, connector, "i1", "plan.pdf", etag="e1", xor="h1")
        delta_pages(api, {None: page([file_item("i1", "plan-final.pdf", etag="e2", xor="h1")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])

        await sync_site(connector)

        assert [r.record_name for r in db.metadata_updates] == ["plan-final.pdf"]
        assert db.content_updates == []

    async def test_a_file_whose_stored_hash_cannot_be_read_is_reindexed(self, connector, api, db) -> None:
        seed_file(db, connector, "i1", "plan.pdf", etag="e1", xor="h1")
        delta_pages(api, {None: page([file_item("i1", "plan.pdf", etag="e1", xor="h1")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])
        db.unreadable_file_records.add(db.records["i1"].id)

        await sync_site(connector)

        assert [r.external_record_id for r in db.content_updates] == ["i1"]

    async def test_a_file_whose_file_node_is_missing_is_reindexed(self, connector, api, db, monkeypatch) -> None:
        seed_file(db, connector, "i1", "plan.pdf", etag="e1", xor="h1")
        delta_pages(api, {None: page([file_item("i1", "plan.pdf", etag="e1", xor="h1")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])

        async def no_file_node(record_id: str) -> None:
            return None

        monkeypatch.setattr(db, "get_file_record_by_id", no_file_node)

        await sync_site(connector)

        assert [r.external_record_id for r in db.content_updates] == ["i1"]

    async def test_one_item_that_cannot_be_processed_does_not_stop_the_others(self, connector, api, db, monkeypatch) -> None:
        delta_pages(api, {None: page([file_item("bad", "broken.pdf"), file_item("ok", "fine.pdf")], delta_link=delta_url("d1"))})
        serve_item(api, "ok", [])
        real_lookup = db.get_record_by_external_id

        async def lookup(connector_id: str, external_id: str) -> object:
            if external_id == "bad":
                raise RuntimeError("database unavailable for this item")
            return await real_lookup(connector_id, external_id)

        monkeypatch.setattr(db, "get_record_by_external_id", lookup)

        await sync_site(connector)

        assert set(db.records) == {"ok"}

    @graph_retry_skipped
    async def test_throttled_delta_request_is_retried_after_the_retry_after_delay(self, connector, api, db, backoff_sleeps) -> None:
        delta_pages(api, {None: page([file_item("i1", "plan.pdf")], delta_link=delta_url("d1"))})
        ok_handler = api._routes[0][2]
        api.on("GET", delta_path(), [graph_error(429, "TooManyRequests", headers={"Retry-After": "7"}), ok_handler])
        serve_item(api, "i1", [])

        await sync_site(connector)

        assert 7 in backoff_sleeps
        assert "i1" in db.records


class TestPermissions:
    async def test_item_sharing_is_mapped_to_users_and_groups_and_an_org_or_anonymous_link_alone_names_no_one(
        self, connector, api, db
    ) -> None:
        serve_item(api, "i1", [
            user_grant("u1", "ana@contoso.com", "owner"),
            group_grant("g-eng", "write"),
            link_grant("organization"),
            link_grant("anonymous"),
        ])

        # Graph's permissions are read for an item with its own permissions (sync adds the link grants).
        permissions = await connector._get_item_permissions(SITE_ID, DRIVE_ID, "i1")

        db.record_permissions["i1"] = permissions
        mapped = {(p.entity_type, p.external_id, p.type) for p in db.record_permissions["i1"]}
        assert mapped == {
            (EntityType.USER, "u1", PermissionType.OWNER),
            (EntityType.GROUP, "g-eng", PermissionType.WRITE),
        }
        assert next(p.email for p in db.record_permissions["i1"] if p.external_id == "u1") == "ana@contoso.com"

    async def test_a_failed_permission_read_keeps_the_stored_access(self, connector, api, db) -> None:
        serve_library_permissions(api, unique_items=((7, ADMIN_FOLDER_ID),))
        seed_file(db, connector, "i1", "plan.pdf", etag="e1")
        db.record_permissions["i1"] = ["kept-grant"]
        delta_pages(api, {None: page([file_item("i1", "plan.pdf", etag=guid_etag(ADMIN_FOLDER_ID, 2))],
                                     delta_link=delta_url("d1"))})
        serve_item(api, "i1", graph_error(403, "accessDenied"))

        await sync_site(connector)

        assert db.record_permissions["i1"] == ["kept-grant"]


class TestDeltaCheckpoints:
    async def test_an_empty_page_with_a_next_link_does_not_end_the_sync(self, connector, api, db, checkpoints) -> None:
        delta_pages(api, {
            None: page([], next_link=delta_url("p2")),
            "p2": page([file_item("i2", "late.pdf")], delta_link=delta_url("d1")),
        })
        serve_item(api, "i2", [])

        await sync_site(connector)

        assert "i2" in db.records
        assert stored_link(checkpoints).get("deltaLink") == delta_url("d1")

    async def test_a_failed_page_keeps_the_last_checkpoint(self, connector, api, db, checkpoints) -> None:
        delta_pages(api, {
            None: page([file_item("i1", "plan.pdf")], delta_link=delta_url("d1")),
            "d1": page([file_item("i2", "b.pdf")], next_link=delta_url("p2")),
            "p2": graph_error(500, "generalException"),
        })
        serve_item(api, "i1", [])
        serve_item(api, "i2", [])
        await sync_site(connector)
        assert stored_link(checkpoints)["deltaLink"] == delta_url("d1")

        await sync_site(connector)

        link = stored_link(checkpoints)
        assert link.get("deltaLink") == delta_url("d1") or link.get("nextLink") == delta_url("p2")

    async def test_a_full_listing_that_was_cut_still_removes_what_was_deleted_at_the_source(
        self, connector, api, db, checkpoints
    ) -> None:
        """Graph refuses the token (410), page 1 of the full listing is stored and page 2 fails. The next run lists the
        library from its beginning, and a file deleted before that, which delta never reports, still goes."""
        pages = {
            None: page([file_item("i1", "plan.pdf"), file_item("gone", "old.pdf")], delta_link=delta_url("d1")),
            "d1": graph_error(410, "resyncRequired"),
            "p2": graph_error(500, "generalException"),
            "d2": page([], delta_link=delta_url("d3")),
        }
        delta_pages(api, pages)
        for item_id in ("i1", "i2", "gone"):
            serve_item(api, item_id, [])
        await sync_site(connector)
        assert set(db.records) == {"i1", "gone"}

        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/gone", graph_error(404, "itemNotFound"))
        pages[None] = page([file_item("i1", "plan.pdf")], next_link=delta_url("p2"))
        await sync_site(connector)
        assert not stored_link(checkpoints).get("nextLink"), "no page of it is saved"
        assert "gone" in db.records, "a listing that did not finish removes nothing"

        pages["p2"] = page([file_item("i2", "budget.pdf")], delta_link=delta_url("d2"))
        await sync_site(connector)

        assert set(db.records) == {"i1", "i2"}
        assert stored_link(checkpoints)["deltaLink"] == delta_url("d2")

        probes = len(api.calls("GET", f"/v1.0/drives/{DRIVE_ID}/items/i1"))
        await sync_site(connector)
        assert len(api.calls("GET", f"/v1.0/drives/{DRIVE_ID}/items/i1")) == probes, "an incremental run asks nothing"

    async def test_a_first_sync_that_was_cut_does_not_read_again_what_it_stored(
        self, connector, api, db, checkpoints
    ) -> None:
        pages = {
            None: page([file_item("i1", "plan.pdf")], next_link=delta_url("p2")),
            "p2": graph_error(500, "generalException"),
        }
        delta_pages(api, pages)
        serve_item(api, "i1", [])
        serve_item(api, "i2", [])
        await sync_site(connector)
        assert not stored_link(checkpoints).get("nextLink")
        reads = len(api.calls("GET", f"/v1.0/drives/{DRIVE_ID}/items/i1"))

        pages["p2"] = page([file_item("i2", "budget.pdf")], delta_link=delta_url("d1"))
        await sync_site(connector)

        assert set(db.records) == {"i1", "i2"}
        assert len(api.calls("GET", f"/v1.0/drives/{DRIVE_ID}/items/i1")) == reads

    @pytest.mark.parametrize("later_page", ["refused", "with a file whose permissions are refused"])
    async def test_someone_taken_off_a_file_of_an_unfinished_listing_loses_it_in_the_next_run(
        self, connector, api, db, later_page
    ) -> None:
        """Graph promises what changed since a listing began only after its last page. Going on from a page that stays
        refused never gets there, and the pages before it would stay as they were read, for good."""
        plan, other = "aaaaaaaa-0000-4000-8000-000000000007", "bbbbbbbb-0000-4000-8000-000000000008"
        ana, bo = (role_assignment(sp_user(n, f"{who}@contoso.com"), "Read") for n, who in ((11, "ana"), (12, "bo")))
        serve_library_permissions(api, unique_items=((7, plan), (8, other)))
        for item_id in ("plan", "other"):
            serve_item(api, item_id, [])
        api.on("GET", f"{LIBRARY_REST}/items(7)/roleassignments", rest_results(ana, bo))
        api.on("GET", f"{LIBRARY_REST}/items(8)/roleassignments", graph_error(403, "accessDenied"))
        delta_pages(api, {
            None: page([file_item("plan", "plan.pdf", etag=guid_etag(plan))], next_link=delta_url("p2")),
            "p2": graph_error(500, "generalException") if later_page == "refused"
            else page([file_item("other", "other.pdf", etag=guid_etag(other))], delta_link=delta_url("d1")),
        })
        await sync_site(connector)
        assert {grant.email for grant in db.record_permissions["plan"]} == {"ana@contoso.com", "bo@contoso.com"}

        api.on("GET", f"{LIBRARY_REST}/items(7)/roleassignments", rest_results(ana))
        await sync_site(connector)

        assert {grant.email for grant in db.record_permissions["plan"]} == {"ana@contoso.com"}

    async def test_a_saved_link_for_another_host_is_discarded_and_the_library_is_read_from_the_start(
        self, connector, api, db, checkpoints
    ) -> None:
        key = connector.drive_delta_sync_point._get_full_sync_point_key(
            generate_record_sync_point_key(SharePointRecordType.DOCUMENT_LIBRARY.value, SITE_ID, DRIVE_ID)
        )
        checkpoints.sync_points[key] = {"deltaLink": "https://evil.example/delta?token=x"}
        delta_pages(api, {None: page([file_item("i1", "plan.pdf")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])

        await sync_site(connector)

        assert all(r.url.host != "evil.example" for r in api.requests)
        assert "i1" in db.records


class TestRetries:
    async def test_a_transient_server_error_listing_libraries_is_retried(self, connector, api, db) -> None:
        api.on("GET", drive_path(), [graph_error(500, "generalException"), page([drive_payload()])])
        delta_pages(api, {None: page([file_item("i1", "plan.pdf")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])

        await sync_site(connector)

        assert "i1" in db.records


def user_member(user_id: str, email: str) -> dict:
    return {"@odata.type": "#microsoft.graph.user", "id": user_id, "mail": email, "displayName": email.split("@")[0]}


def group_member(group_id: str) -> dict:
    return {"@odata.type": "#microsoft.graph.group", "id": group_id, "displayName": group_id}


def groups_delta_url(token: str) -> str:
    return f"{GRAPH}/groups/delta?$deltatoken={token}"


def serve_groups_delta(api, pages_by_token: dict) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        answer = pages_by_token[api.query(request).get("$deltatoken")]
        return answer if isinstance(answer, httpx.Response) else json_response(answer)

    api.on("GET", GROUPS_DELTA, handler)


def group_link(checkpoints) -> dict:
    return checkpoints.values_for("organization/org-1") or {}


def serve_group(api, group_id: str, members: list, *, containers: list | None = None) -> None:
    """A group's flattened members (transitiveMembers) and the groups it is in (transitiveMemberOf)."""
    api.on("GET", f"/v1.0/groups/{group_id}/transitiveMembers", page(members))
    api.on("GET", f"/v1.0/groups/{group_id}/transitiveMemberOf", page(containers or []))


class TestAzureAdGroups:
    async def test_first_sync_saves_every_group_with_all_member_pages_and_nested_members(
        self, connector, api, db, checkpoints
    ) -> None:
        serve_groups_delta(api, {None: page([{"id": "g1"}], delta_link=groups_delta_url("D1"))})
        api.on("GET", "/v1.0/groups", page([{"id": "g1", "displayName": "Eng"}]))

        def members(request: httpx.Request) -> httpx.Response:
            if api.query(request).get("$skiptoken") == "2":
                # transitiveMembers lists a nested group and, flattened, the people in it.
                return json_response(page([group_member("g-nested"), user_member("u2", "bo@contoso.com")]))
            return json_response(page([user_member("u1", "ana@contoso.com")],
                                      next_link=f"{GRAPH}/groups/g1/transitiveMembers?$skiptoken=2"))

        api.on("GET", "/v1.0/groups/g1/transitiveMembers", members)

        await connector._sync_azure_ad_groups()

        assert db.user_groups == {"g1": ["ana@contoso.com", "bo@contoso.com"]}
        assert group_link(checkpoints)["deltaLink"] == groups_delta_url("D1")

    async def test_delta_removes_deleted_groups_and_rereads_changed_ones(self, connector, api, db, checkpoints) -> None:
        serve_groups_delta(api, {
            None: page([], delta_link=groups_delta_url("D1")),
            "D1": page([
                {"id": "g-old", "@removed": {"reason": "deleted"}},
                {"id": "g1", "displayName": "Eng", "members@delta": [
                    {"@odata.type": "#microsoft.graph.user", "id": "u2", "@removed": {"reason": "deleted"}}]},
            ], delta_link=groups_delta_url("D2")),
        })
        api.on("GET", "/v1.0/groups", page([]))
        await connector._sync_azure_ad_groups()
        db.user_groups.update({"g-old": ["x@contoso.com"], "g1": ["ana@contoso.com", "bo@contoso.com"]})
        serve_group(api, "g1", [user_member("u1", "ana@contoso.com")])

        await connector._sync_azure_ad_groups()

        assert db.deleted_groups == ["g-old"]
        assert db.user_groups == {"g1": ["ana@contoso.com"]}
        assert group_link(checkpoints)["deltaLink"] == groups_delta_url("D2")

    async def test_a_change_in_a_nested_group_is_read_again_on_the_groups_that_contain_it(
        self, connector, api, db, checkpoints
    ) -> None:
        serve_groups_delta(api, {
            None: page([], delta_link=groups_delta_url("D1")),
            # Graph reports Bo leaving g-leads only; Eng holds g-leads, so Eng's flattened members change too.
            "D1": page([{"id": "g-leads", "displayName": "Leads"}], delta_link=groups_delta_url("D2")),
        })
        api.on("GET", "/v1.0/groups", page([]))
        await connector._sync_azure_ad_groups()
        db.user_groups.update({"g-eng": ["ana@contoso.com", "bo@contoso.com"], "g-leads": ["bo@contoso.com"]})
        serve_group(api, "g-leads", [], containers=[{"@odata.type": "#microsoft.graph.group", "id": "g-eng",
                                                     "displayName": "Eng"}])
        serve_group(api, "g-eng", [user_member("u1", "ana@contoso.com")])

        await connector._sync_azure_ad_groups()

        assert db.user_groups == {"g-eng": ["ana@contoso.com"], "g-leads": []}
        assert group_link(checkpoints)["deltaLink"] == groups_delta_url("D2")

    async def test_a_group_write_the_database_refuses_is_read_again_on_the_next_run(self, connector, api, db, checkpoints) -> None:
        serve_groups_delta(api, {
            None: page([], delta_link=groups_delta_url("D1")),
            "D1": page([
                {"id": "g1", "displayName": "Eng", "members@delta": [
                    {"@odata.type": "#microsoft.graph.user", "id": "u2", "@removed": {"reason": "deleted"}}]},
            ], delta_link=groups_delta_url("D2")),
        })
        api.on("GET", "/v1.0/groups", page([]))
        await connector._sync_azure_ad_groups()
        db.user_groups["g1"] = ["ana@contoso.com", "bo@contoso.com"]
        serve_group(api, "g1", [user_member("u1", "ana@contoso.com")])
        db.fail_group_write.add("g1")

        with pytest.raises(RuntimeError, match="database unavailable"):
            await connector._sync_azure_ad_groups()

        assert db.user_groups == {"g1": ["ana@contoso.com", "bo@contoso.com"]}
        assert group_link(checkpoints)["deltaLink"] == groups_delta_url("D1")

        db.fail_group_write.clear()
        await connector._sync_azure_ad_groups()

        assert db.user_groups == {"g1": ["ana@contoso.com"]}
        assert group_link(checkpoints)["deltaLink"] == groups_delta_url("D2")

    async def test_a_refused_group_write_on_a_later_page_is_read_again_without_losing_a_deletion_after_it(
        self, connector, api, db, checkpoints
    ) -> None:
        serve_groups_delta(api, {
            None: page([], delta_link=groups_delta_url("D1")),
            "D1": page([], next_link=groups_delta_url("P2")),
            "P2": page([
                {"id": "g1", "displayName": "Eng", "members@delta": [
                    {"@odata.type": "#microsoft.graph.user", "id": "u2", "@removed": {"reason": "deleted"}}]},
            ], next_link=groups_delta_url("P3")),
            "P3": page([{"id": "g-old", "@removed": {"reason": "deleted"}}], delta_link=groups_delta_url("D2")),
        })
        api.on("GET", "/v1.0/groups", page([]))
        await connector._sync_azure_ad_groups()
        db.user_groups["g-old"] = ["x@contoso.com"]
        serve_group(api, "g1", [user_member("u1", "ana@contoso.com")])
        db.fail_group_write.add("g1")

        with pytest.raises(RuntimeError, match="database unavailable"):
            await connector._sync_azure_ad_groups()

        assert group_link(checkpoints)["nextLink"] == groups_delta_url("P2"), "stopped on the page with the change"

        db.fail_group_write.clear()
        await connector._sync_azure_ad_groups()

        assert db.user_groups == {"g1": ["ana@contoso.com"]}, "Bo is out, and the group deleted on the next page is gone"
        assert db.deleted_groups == ["g-old"]
        assert group_link(checkpoints)["deltaLink"] == groups_delta_url("D2")

    async def test_a_failed_member_read_keeps_the_stored_members(self, connector, api, db, checkpoints) -> None:
        serve_groups_delta(api, {
            None: page([], delta_link=groups_delta_url("D1")),
            "D1": page([{"id": "g1", "displayName": "Eng"}], delta_link=groups_delta_url("D2")),
        })
        api.on("GET", "/v1.0/groups", page([]))
        await connector._sync_azure_ad_groups()
        db.user_groups["g1"] = ["ana@contoso.com"]
        api.on("GET", "/v1.0/groups/g1/transitiveMemberOf", page([]))
        api.on("GET", "/v1.0/groups/g1/transitiveMembers", graph_error(500, "generalException"))

        await connector._sync_azure_ad_groups()

        assert db.user_groups["g1"] == ["ana@contoso.com"]
        assert group_link(checkpoints)["deltaLink"] == groups_delta_url("D1"), "the change is read again next run"

    async def test_an_interrupted_group_delta_resumes_from_the_saved_page(self, connector, api, db, checkpoints) -> None:
        serve_groups_delta(api, {
            None: page([], delta_link=groups_delta_url("D1")),
            "D1": page([], next_link=groups_delta_url("P2")),
            "P2": graph_error(500, "generalException"),
        })
        api.on("GET", "/v1.0/groups", page([]))
        await connector._sync_azure_ad_groups()
        with pytest.raises(ODataError):
            await connector._sync_azure_ad_groups()
        db.user_groups["g-old"] = ["x@contoso.com"]
        serve_groups_delta(api, {
            None: page([], delta_link=groups_delta_url("D9")),
            "P2": page([{"id": "g-old", "@removed": {"reason": "deleted"}}], delta_link=groups_delta_url("D2")),
        })

        await connector._sync_azure_ad_groups()

        assert db.deleted_groups == ["g-old"]

    async def test_a_full_refresh_still_applies_the_deletions_the_stored_link_reports(
        self, connector, api, db, checkpoints
    ) -> None:
        """The full read lists only groups that exist, and its new link starts after the deletion."""
        serve_groups_delta(api, {None: page([], delta_link=groups_delta_url("D1"))})
        api.on("GET", "/v1.0/groups", page([]))
        await connector._sync_azure_ad_groups()
        db.user_groups["g-old"] = ["x@contoso.com"]
        serve_groups_delta(api, {
            None: page([], delta_link=groups_delta_url("D3")),
            "D1": page([{"id": "g-old", "@removed": {"reason": "deleted"}}], delta_link=groups_delta_url("D2")),
        })
        connector._refresh_all_groups = True  # An account was disabled since the last run.

        await connector._sync_azure_ad_groups()

        assert db.deleted_groups == ["g-old"]
        assert group_link(checkpoints)["deltaLink"] == groups_delta_url("D3")

    async def test_a_full_refresh_keeps_the_stored_link_when_it_cannot_be_read(self, connector, api, db, checkpoints) -> None:
        serve_groups_delta(api, {None: page([], delta_link=groups_delta_url("D1"))})
        api.on("GET", "/v1.0/groups", page([]))
        await connector._sync_azure_ad_groups()
        serve_groups_delta(api, {
            None: page([], delta_link=groups_delta_url("D3")),
            "D1": graph_error(500, "generalException"),
        })
        connector._refresh_all_groups = True

        await connector._sync_azure_ad_groups()

        assert group_link(checkpoints)["deltaLink"] == groups_delta_url("D1"), "its deletions are read next run"


def rest_users(*entries: dict) -> dict:
    return {"d": {"results": list(entries)}}


SITE_REST = "/sites/eng/_api/web"


def serve_site(api) -> None:
    api.on("GET", "/v1.0/sites", page([]))
    api.on("GET", f"/v1.0/sites/{SITE_ID}", site_payload())
    api.on("GET", f"/v1.0/sites/{SITE_ID}/sites", page([]))


class TestSiteAccess:
    async def test_every_role_assignment_of_the_site_becomes_site_access(self, connector, api) -> None:
        connector._site_groups_read.add(SITE_ID)  # A run lists the site's groups before it builds any grant.
        serve_site(api)
        await connector._get_all_sites()
        m365_id = "0a1b2c3d-0000-4000-8000-000000000001"
        owners_claim = f"c:0o.c|federateddirectoryclaimprovider|{m365_id}_o"
        api.on("GET", f"/v1.0/groups/{m365_id}/owners", page([user_member("u-owner", "olu@contoso.com")]))
        api.on("GET", f"{SITE_REST}/roleassignments", rest_users(
            role_assignment(sp_group(3, "Eng Owners"), "Full Control"),
            role_assignment(sp_group(4, "Eng Members"), "Edit"),
            role_assignment(sp_group(5, "Eng Visitors"), "Read"),
            role_assignment({"LoginName": owners_claim, "Title": "Eng Owners", "PrincipalType": 4}, "Full Control"),
            # People and claims granted on the site directly, not through a SharePoint group.
            role_assignment(sp_user(11, "ana@contoso.com"), "Edit"),
            role_assignment({"LoginName": EEEU_CLAIM, "Title": "Everyone except external users", "PrincipalType": 4}, "Read"),
            role_assignment(sp_group(20, "Limited Access System Group"), "Limited Access"),
        ))

        permissions = await connector._get_site_permissions(SITE_ID)

        # The owners claim reaches the group's owners; the tenant-wide claim is held by its own group.
        assert mapped(permissions) == {
            (EntityType.GROUP, f"{SITE_ID}-3", PermissionType.OWNER),
            (EntityType.GROUP, f"{SITE_ID}-4", PermissionType.WRITE),
            (EntityType.GROUP, f"{SITE_ID}-5", PermissionType.READ),
            (EntityType.USER, "u-owner", PermissionType.OWNER),
            (EntityType.USER, "11", PermissionType.WRITE),
            (EntityType.GROUP, "sharepoint-everyone-except-external", PermissionType.READ),
        }
        rest_calls = [r for r in api.requests if r.url.host == SP_HOST]
        assert rest_calls and all(bearer(r).startswith("Bearer fake-graph-token-") for r in rest_calls)

    @pytest.mark.parametrize("level", [
        permission_level("Beschränkter Zugriff", 1, 134287360),
        # Web-Only Limited Access on a site made in German; Microsoft documents no kind for it.
        permission_level("Beschränkter Zugriff nur für das Web", 0, 134287360),
        permission_level("Beschränkter Zugriff nur für das Web", 9, 134287360),
        permission_level("Open the site only", 0, 65536),
    ], ids=["limited-access", "web-only-kind-0", "web-only-kind-9", "custom-level"])
    async def test_a_level_without_view_items_opens_nothing_whatever_it_is_called(self, connector, api, level) -> None:
        """SharePoint gives such a level on the site to whoever was given one file of it."""
        serve_site(api)
        await connector._get_all_sites()
        api.on("GET", f"{SITE_REST}/roleassignments", rest_users(
            role_assignment(sp_user(11, "ana@contoso.com"), level),
            role_assignment(sp_user(12, "bo@contoso.com"), level, permission_level("Lesen", 2, 138612833)),
            # Restricted View, the level of a link that blocks downloads, has View Items: the file is shown.
            role_assignment(sp_user(13, "cy@contoso.com"), permission_level("Eingeschränkte Ansicht", 8, 134418433)),
        ))

        assert mapped(await connector._get_site_permissions(SITE_ID)) == {
            (EntityType.USER, "12", PermissionType.READ), (EntityType.USER, "13", PermissionType.READ),
        }

    @pytest.mark.parametrize("allows", [None, {}, {"High": "176"}, {"High": "176", "Low": "?"}])
    async def test_a_level_that_does_not_say_what_it_allows_makes_the_access_unknown(self, connector, api, allows) -> None:
        serve_site(api)
        await connector._get_all_sites()
        level = {**permission_level("Read"), "BasePermissions": allows}
        api.on("GET", f"{SITE_REST}/roleassignments", rest_users(
            role_assignment(sp_user(11, "ana@contoso.com"), level), role_assignment(sp_user(12, "bo@contoso.com"), "Read"),
        ))

        assert await connector._get_site_permissions(SITE_ID) is None, "an empty or shorter list would be written"

    async def test_a_failed_site_access_read_keeps_the_stored_access(self, connector, api, db) -> None:
        serve_site(api)
        api.on("GET", "/v1.0/users", page([{"id": "u1", "displayName": "Ana", "mail": "ana@contoso.com", "accountEnabled": True}], count=1))
        api.on("GET", GROUPS_DELTA, page([], delta_link=groups_delta_url("D1")))
        api.on("GET", "/v1.0/groups", page([]))
        api.on("GET", f"{SITE_REST}/sitegroups", rest_users())
        db.record_group_permissions[SITE_ID] = ["stored-grant"]
        api.on("GET", f"{SITE_REST}/roleassignments", graph_error(503, "serviceNotAvailable"))

        with left_out(connector, "permissions of site"):
            await connector.run_sync()

        assert db.record_group_permissions[SITE_ID] == ["stored-grant"]


class TestSiteGroups:
    async def test_site_group_members_are_read_from_sharepoint(self, connector, api, db) -> None:
        serve_site(api)
        api.on("GET", GROUPS_DELTA, page([], delta_link=groups_delta_url("D1")))
        api.on("GET", "/v1.0/groups", page([]))
        api.on("GET", f"{SITE_REST}/sitegroups", rest_users({"Id": 7, "Title": "Designers", "Description": "Design"}))
        api.on("GET", f"{SITE_REST}/sitegroups/GetById(7)/users", rest_users(
            {"Id": 11, "Title": "Ana", "Email": "ana@contoso.com", "PrincipalType": 1, "LoginName": "i:0#.f|membership|ana"}))

        await connector._sync_user_groups()

        assert db.user_groups[f"{SITE_ID}-7"] == ["ana@contoso.com"]

    async def test_a_sharing_links_group_is_saved_with_the_people_who_redeemed_the_link(self, connector, api, db) -> None:
        """A link's group is hidden in the SharePoint UI but is a site group; its members are the link's redeemers."""
        serve_site(api)
        api.on("GET", GROUPS_DELTA, page([], delta_link=groups_delta_url("D1")))
        api.on("GET", "/v1.0/groups", page([]))
        api.on("GET", f"{SITE_REST}/sitegroups", rest_users({"Id": 31, "Title": "SharingLinks.0f6e.OrganizationEdit.9a1b"}))
        api.on("GET", f"{SITE_REST}/sitegroups/GetById(31)/users", rest_users(
            {"Id": 12, "Title": "Raj", "Email": "raj@contoso.com", "PrincipalType": 1, "LoginName": "i:0#.f|membership|raj"}))

        await connector._sync_user_groups()

        assert db.user_groups[f"{SITE_ID}-31"] == ["raj@contoso.com"]

    async def test_a_deleted_m365_group_left_in_a_site_group_grants_nobody(self, connector, api, db) -> None:
        """SharePoint keeps the claim of a Microsoft 365 group after the group is deleted; Graph answers 404 for it."""
        gone = "c227ac08-bd29-4e04-a43d-b406d8cc916d"
        serve_site(api)
        api.on("GET", GROUPS_DELTA, page([], delta_link=groups_delta_url("D1")))
        api.on("GET", "/v1.0/groups", page([]))
        api.on("GET", f"{SITE_REST}/sitegroups", rest_users({"Id": 14, "Title": "IT editors"}))
        api.on("GET", f"{SITE_REST}/sitegroups/GetById(14)/users", rest_users(
            {"Id": 9, "Title": "Devs Members", "PrincipalType": 4,
             "LoginName": f"c:0o.c|federateddirectoryclaimprovider|{gone}"},
            {"Id": 11, "Title": "Ana", "Email": "ana@contoso.com", "PrincipalType": 1, "LoginName": "i:0#.f|membership|ana"}))
        api.on("GET", f"/v1.0/groups/{gone}/transitiveMembers", graph_error(404, "Request_ResourceNotFound"))

        await connector._sync_user_groups()

        assert db.user_groups[f"{SITE_ID}-14"] == ["ana@contoso.com"]
        assert connector._health.complete
        assert connector._site_group_permissions(SITE_ID, "14", PermissionType.WRITE)

    async def test_a_failed_site_group_member_read_keeps_the_stored_members(self, connector, api, db) -> None:
        serve_site(api)
        api.on("GET", GROUPS_DELTA, page([], delta_link=groups_delta_url("D1")))
        api.on("GET", "/v1.0/groups", page([]))
        db.user_groups[f"{SITE_ID}-7"] = ["ana@contoso.com"]
        api.on("GET", f"{SITE_REST}/sitegroups", rest_users({"Id": 7, "Title": "Designers"}))
        api.on("GET", f"{SITE_REST}/sitegroups/GetById(7)/users", graph_error(503, "serviceNotAvailable"))

        await connector._sync_user_groups()

        assert db.user_groups[f"{SITE_ID}-7"] == ["ana@contoso.com"]

    async def test_a_site_whose_groups_cannot_be_listed_keeps_its_stored_group_grants(self, connector, api) -> None:
        """Which of its groups hold "Everyone" is unknown, so what they grant is unknown, not nothing."""
        serve_site(api)
        api.on("GET", GROUPS_DELTA, page([], delta_link=groups_delta_url("D1")))
        api.on("GET", "/v1.0/groups", page([]))
        api.on("GET", f"{SITE_REST}/sitegroups", graph_error(403, "accessDenied"))
        await connector._sync_user_groups()
        api.on("GET", f"{SITE_REST}/roleassignments", rest_users(role_assignment(sp_group(5, "Eng Visitors"), "Read")))

        assert await connector._get_site_permissions(SITE_ID) is None

    async def test_a_group_grant_read_before_the_sites_groups_is_unknown(self, connector, api) -> None:
        """A reindex reads grants without listing site groups first."""
        serve_site(api)
        await connector._get_all_sites()
        api.on("GET", f"{SITE_REST}/roleassignments", rest_users(role_assignment(sp_group(5, "Eng Visitors"), "Read")))

        assert await connector._get_site_permissions(SITE_ID) is None


CREATED_TS = "2024-02-01T00:00:00Z"


def site_page(page_id: str, title: str, etag: str = "pe1") -> dict:
    return {"@odata.type": "#microsoft.graph.sitePage", "id": page_id, "name": f"{title}.aspx", "title": title,
            "eTag": etag, "webUrl": f"{SITE_URL}/SitePages/{title}.aspx",
            "createdDateTime": CREATED_TS, "lastModifiedDateTime": CREATED_TS}


def page_checkpoint(checkpoints) -> dict:
    return checkpoints.values_for(f"{RecordGroupType.SHAREPOINT_SITE.value}/{SITE_ID}") or {}


class TestSitePages:
    async def test_pages_are_saved_and_every_run_lists_every_page(self, connector, api, db) -> None:
        serve_site(api)
        await connector._get_all_sites()
        api.on("GET", PAGES, page([site_page("pg1", "Home")]))
        delta_pages(api, {None: page([], delta_link=delta_url("d1"))})

        await sync_site(connector)
        await sync_site(connector)

        assert db.by_name("Home - Eng").external_record_id == "pg1"
        # No filter on lastModifiedDateTime: that compared the source's clock with this server's, and
        # could not tell a deleted page from an unchanged one.
        filters = [api.query(r).get("$filter") for r in api.calls("GET", PAGES)]
        assert filters == [None, None]

    async def test_every_page_of_site_pages_is_read(self, connector, api, db) -> None:
        serve_site(api)
        await connector._get_all_sites()

        def pages(request: httpx.Request) -> httpx.Response:
            if api.query(request).get("$skiptoken") == "2":
                return json_response(page([site_page("pg2", "News")]))
            return json_response(page([site_page("pg1", "Home")], next_link=f"{GRAPH}/sites/{SITE_ID}/pages?$skiptoken=2"))

        api.on("GET", PAGES, pages)
        serve_page_library(api, page_library_item(1, "pg1", "Home.aspx"), page_library_item(2, "pg2", "News.aspx"))
        delta_pages(api, {None: page([], delta_link=delta_url("d1"))})

        await sync_site(connector)

        assert {"pg1", "pg2"} <= set(db.records)

    async def test_the_pages_of_a_site_made_in_german_are_saved(self, connector, api, db) -> None:
        """Its page library is titled Websiteseiten, so SharePoint knows none titled Site Pages; the address is the same."""
        serve_site(api)
        await connector._get_all_sites()
        api.on("GET", PAGES, page([site_page(HOME_PAGE_ID, "Start")]))
        api.on("GET", f"{SITE_REST}/lists/getbytitle('Site Pages')", graph_error(404, "-1, System.ArgumentException"))
        serve_empty_delta(api)

        await sync_site(connector)

        assert db.by_name("Start - Eng").inherit_permissions is True
        assert connector._health.complete

    @pytest.mark.parametrize(("site_url", "address"), [
        (f"https://{SP_HOST}", "/SitePages"),
        (f"https://{SP_HOST}/sites/eng/", "/sites/eng/SitePages"),
        (f"https://{SP_HOST}/sites/eng/plans", "/sites/eng/plans/SitePages"),
        (f"https://{SP_HOST}/sites/o'brien", "/sites/o''brien/SitePages"),
        (f"https://{SP_HOST}/sites/o%27brien", "/sites/o''brien/SitePages"),
        (f"https://{SP_HOST}/sites/eng/b%C3%BCro 7", "/sites/eng/büro 7/SitePages"),
        (f"https://{SP_HOST}/sites/eng/büro%207", "/sites/eng/büro 7/SitePages"),
        (f"https://{SP_HOST}/sites/a;b", "/sites/a;b/SitePages"),
    ], ids=["root-site", "site", "subsite", "apostrophe", "encoded-apostrophe", "umlaut-and-space", "the-other-way-round", "semicolon"])
    async def test_the_page_library_is_asked_for_at_the_address_of_its_site(self, connector, api, site_url, address) -> None:
        await connector._get_site_pages_scope("another-site", web_url=site_url)

        asked = next(api.path_of(r) for r in api.requests if r.url.host == SP_HOST)
        assert asked.endswith(f"/_api/web/GetList('{address}')"), "SharePoint reads the address after decoding the request"

    async def test_a_site_without_a_page_library_is_no_failure(self, connector, api, db) -> None:
        serve_site(api)
        await connector._get_all_sites()
        api.on("GET", SITE_PAGES_REST, graph_error(404, "-2147024894, System.IO.FileNotFoundException"))
        serve_empty_delta(api)

        await sync_site(connector)

        assert connector._health.complete
        assert connector._health.error_class is None, "a part that fails later gives the run its own class"
        assert api.calls("GET", SITE_PAGES_REST) == [], "no page is listed, so nothing is asked"

    async def test_pages_of_a_library_that_is_not_at_its_address_wait(self, connector, api, db) -> None:
        serve_site(api)
        await connector._get_all_sites()
        seed_page(db, connector, SECRET_PAGE_ID, "Secret", etag="pe1", permissions=["hr-only"])
        api.on("GET", PAGES, page([site_page(SECRET_PAGE_ID, "Secret"), site_page(HOME_PAGE_ID, "Home")]))
        api.on("GET", SITE_PAGES_REST, graph_error(404, "-2147024894, System.IO.FileNotFoundException"))
        serve_empty_delta(api)

        await sync_site(connector)

        assert HOME_PAGE_ID not in db.records
        assert db.record_permissions[SECRET_PAGE_ID] == ["hr-only"] and db.permission_updates == []
        assert not connector._health.complete

    async def test_a_deleted_page_is_removed_and_a_failed_listing_removes_nothing(self, connector, api, db) -> None:
        serve_site(api)
        await connector._get_all_sites()
        api.on("GET", PAGES, page([site_page("pg1", "Home"), site_page("pg2", "News")]))
        delta_pages(api, {None: page([], delta_link=delta_url("d1"))})
        await sync_site(connector)
        api.on("GET", PAGES, graph_error(503, "serviceNotAvailable"))

        await sync_site(connector)

        assert {"pg1", "pg2"} <= set(db.records), "a listing that failed says nothing about what is gone"
        api.on("GET", PAGES, page([site_page("pg1", "Home")]))

        await sync_site(connector)

        assert "pg1" in db.records and "pg2" not in db.records


class TestFullRun:
    async def test_run_sync_saves_users_the_site_its_library_and_files(self, connector, api, db) -> None:
        serve_site(api)
        api.on("GET", "/v1.0/users", page([{"id": "u1", "displayName": "Ana", "mail": "ana@contoso.com", "accountEnabled": True}], count=1))
        api.on("GET", GROUPS_DELTA, page([], delta_link=groups_delta_url("D1")))
        api.on("GET", "/v1.0/groups", page([]))
        api.on("GET", f"{SITE_REST}/sitegroups", rest_users())
        api.on("GET", f"{SITE_REST}/roleassignments", rest_users(role_assignment(sp_user(11, "ana@contoso.com"), "Edit")))
        delta_pages(api, {None: page([file_item("i1", "plan.pdf")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [user_grant("u1", "ana@contoso.com")])

        await connector.run_sync()

        assert [u.email for u in db.app_users] == ["ana@contoso.com"]
        assert [(p.email, p.type) for p in db.record_group_permissions[SITE_ID]] == [("ana@contoso.com", PermissionType.WRITE)]
        assert db.record_groups[DRIVE_ID].group_type == RecordGroupType.DRIVE
        assert db.by_name("plan.pdf").external_record_group_id == DRIVE_ID

    async def test_incremental_sync_picks_up_new_files(self, connector, api, db) -> None:
        serve_site(api)
        api.on("GET", "/v1.0/users", page([{"id": "u1", "displayName": "Ana", "mail": "ana@contoso.com", "accountEnabled": True}], count=1))
        api.on("GET", GROUPS_DELTA, page([], delta_link=groups_delta_url("D1")))
        api.on("GET", "/v1.0/groups", page([]))
        api.on("GET", f"{SITE_REST}/sitegroups", rest_users())
        api.on("GET", f"{SITE_REST}/roleassignments", rest_users())
        delta_pages(api, {None: page([file_item("i1", "plan.pdf")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])

        await connector.run_incremental_sync()

        assert "i1" in db.records


class TestAuthorship:
    async def test_a_library_files_creator_and_last_editor_come_from_the_delta_payload(self, connector, api, db) -> None:
        item = file_item("i1", "plan.pdf")
        item["createdBy"] = {"user": {"id": "u-ana", "displayName": "Ana", "email": "ana@acme.com"}}
        item["lastModifiedBy"] = {"application": {"id": "app-sync", "displayName": "Migration Tool"}}
        delta_pages(api, {None: page([item], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])

        await sync_site(connector)

        plan = db.by_name("plan.pdf")
        assert plan.authored_by == SourcePerson(source_id="u-ana", email="ana@acme.com", display_name="Ana")
        assert plan.last_modified_by == SourcePerson(
            source_id="app-sync", display_name="Migration Tool", is_service_account=True
        )

    async def test_a_pages_creator_and_last_editor_come_from_the_page_listing(self, connector, api, db) -> None:
        serve_site(api)
        await connector._get_all_sites()
        listed = site_page("pg1", "Home")
        listed["createdBy"] = {"user": {"id": "u-ana", "displayName": "Ana", "email": "ana@acme.com"}}
        listed["lastModifiedBy"] = {"user": {"id": "u-ben", "displayName": "Ben"}}
        api.on("GET", PAGES, page([listed]))
        delta_pages(api, {None: page([], delta_link=delta_url("d1"))})

        await sync_site(connector)

        home = db.by_name("Home - Eng")
        assert home.authored_by == SourcePerson(source_id="u-ana", email="ana@acme.com", display_name="Ana")
        assert home.last_modified_by == SourcePerson(source_id="u-ben", display_name="Ben")

    async def test_a_list_items_creator_and_last_editor_are_kept(self, connector) -> None:
        payload = {
            "id": "7", "eTag": "le1", "webUrl": f"{SITE_URL}/Lists/Tasks/7_.000",
            "createdDateTime": "2024-01-01T00:00:00Z", "lastModifiedDateTime": "2024-05-01T10:00:00Z",
            "createdBy": {"user": {"id": "u-ana", "displayName": "Ana"}},
            "lastModifiedBy": {"user": {"displayName": "System Account"}},
            "fields": {"Title": "Ship it"},
        }
        node = JsonParseNodeFactory().get_root_parse_node("application/json", json.dumps(payload).encode())

        record = await connector._create_list_item_record(node.get_object_value(ListItem), SITE_ID, "list-1")

        assert record.authored_by == SourcePerson(source_id="u-ana", display_name="Ana")
        assert record.last_modified_by is not None and record.last_modified_by.is_service_account


ADMIN_FOLDER_ID = "9617aacb-e380-454f-ae8e-7fd2526ed289"
SHARED_PDF_ID = "9d3f757b-2a74-4695-8ea4-60dcc5c5276c"
INHERITING_ID = "3e5a6276-a93f-4219-976e-f6fe93e9b84d"
SECRET_PAGE_ID = "156c4769-bb86-4d8f-9ae1-6b99bb1b7b44"
HOME_PAGE_ID = "be12b84f-63cd-474b-94a7-e0cfe77c2ad0"
M365_GROUP_ID = "5f0e9a1c-0000-4000-8000-0000000000aa"
ADMIN_ROLE_ID = "9908e57b-4444-4a0e-af96-e8ca83c0a0e5"
SECURITY_GROUP_ID = "32537252-0676-4c47-a372-2d9356345611"
EEEU_CLAIM = "c:0-.f|rolemanager|spo-grid-all-users/tenant-1"


def mapped(permissions) -> set:
    return {(p.entity_type, p.external_id, p.type) for p in permissions}


def serve_empty_delta(api) -> None:
    delta_pages(api, {None: page([], delta_link=delta_url("d1"))})


def drafts_only(api, refusal: httpx.Response) -> object:
    """A list that gives its draft settings (none: no drafts) and refuses its permissions with ``refusal``."""
    def answer(request: httpx.Request) -> httpx.Response:
        if "DraftVersionVisibility" in api.query(request).get("$select", ""):
            return json_response(rest_body(NO_DRAFTS))
        return httpx.Response(refusal.status_code, headers=refusal.headers, content=refusal.content)
    return answer


def published_page(api, page_id: str) -> None:
    """A page whose current version every reader sees, as a reindex asks for it."""
    api.on("GET", f"{SITE_REST}/GetFileById('{page_id}')/ListItemAllFields",
           rest_body({"OData__UIVersionString": "1.0", "OData__ModerationStatus": 0, "ParentList": NO_DRAFTS}))


def permission_reads(api, path: str) -> list[httpx.Request]:
    return [r for r in api.calls("GET", path) if "DraftVersionVisibility" not in api.query(r).get("$select", "")]


def unreadable_library(api) -> None:
    """A library with unique content whose permissions SharePoint REST refuses to give."""
    serve_library_permissions(api, unique=True, unique_items=((7, ADMIN_FOLDER_ID),))
    api.on("GET", LIBRARY_REST, drafts_only(api, graph_error(500, "serverError")))


async def unreadable_site_pages(connector, api) -> None:
    serve_site(api)
    await connector._get_all_sites()
    api.on("GET", SITE_PAGES_REST, drafts_only(api, graph_error(500, "serverError")))


def seed_page(db, connector, page_id: str, title: str, *, etag: str, permissions=None) -> SharePointPageRecord:
    record = SharePointPageRecord(
        id=f"rec-{page_id}", record_name=f"{title} - Eng", record_type="SHAREPOINT_PAGE",
        record_group_type=RecordGroupType.SHAREPOINT_SITE, external_record_group_id=SITE_ID,
        external_record_id=page_id, external_revision_id=etag, version=0, origin="CONNECTOR",
        connector_name=connector.connector_name, connector_id=connector.connector_id,
    )
    db.seed_record(record, permissions)
    return record


class TestUniquePermissions:
    """Graph marks no driveItem permission as inherited; SharePoint REST says which items are unique."""

    async def test_a_unique_item_stops_inheriting_and_keeps_its_full_acl_with_site_groups(self, connector, api, db) -> None:
        connector._site_groups_read.add(SITE_ID)  # A run lists the site's groups before it builds any grant.
        serve_library_permissions(api, unique_items=((7, ADMIN_FOLDER_ID), (9, SHARED_PDF_ID)))
        api.on("GET", f"{LIBRARY_REST}/items(7)/roleassignments", rest_results(
            role_assignment(sp_group(3, "IT Team Site Owners"), "Full Control"),
            role_assignment({"LoginName": f"c:0o.c|federateddirectoryclaimprovider|{M365_GROUP_ID}",
                             "Title": "Hello World Members", "PrincipalType": 4}, "Edit"),
        ))
        api.on("GET", f"{LIBRARY_REST}/items(9)/roleassignments", rest_results())
        delta_pages(api, {None: page([
            root_item(),
            file_item("i-admin", "privatekey.key", etag=guid_etag(ADMIN_FOLDER_ID)),
            file_item("i-shared", "letter.pdf", etag="e9", list_item_unique_id=SHARED_PDF_ID),
        ], delta_link=delta_url("d1"))})
        serve_item(api, "i-admin", [
            site_group_grant("3", "IT Team Site Owners", "owner"),
            m365_grant("hello-world", "Hello World Members", "write"),
        ])
        serve_item(api, "i-shared", [link_grant("organization", "edit")])

        await sync_site(connector)

        admin = db.records["i-admin"]
        assert admin.inherit_permissions is False
        assert mapped(db.record_permissions["i-admin"]) == {
            (EntityType.GROUP, f"{SITE_ID}-3", PermissionType.OWNER),
            (EntityType.GROUP, M365_GROUP_ID, PermissionType.WRITE),
        }
        assert db.records["i-shared"].inherit_permissions is False, "sharepointIds.listItemUniqueId is read too"
        assert db.records[f"{DRIVE_ID}:root:{ROOT_ITEM_ID}"].inherit_permissions is True

    async def test_an_organization_links_redeemers_come_from_its_group_in_the_role_assignments(
        self, connector, api, db
    ) -> None:
        """Graph lists no grantee on an organization link; SharePoint holds its redeemers in the link's group."""
        connector._site_groups_read.add(SITE_ID)  # A run lists the site's groups before it builds any grant.
        link_group = "SharingLinks.0f6e.OrganizationEdit.9a1b"
        serve_library_permissions(api, unique_items=((9, SHARED_PDF_ID),))
        api.on("GET", f"{LIBRARY_REST}/items(9)/roleassignments", rest_results(
            role_assignment(sp_group(3, "IT Team Site Owners"), "Full Control"),
            role_assignment(sp_group(31, link_group), "Contribute"),
        ))
        delta_pages(api, {None: page([
            file_item("i-shared", "letter.pdf", etag="e9", list_item_unique_id=SHARED_PDF_ID),
        ], delta_link=delta_url("d1"))})
        serve_item(api, "i-shared", [link_grant("organization", "edit")])

        await sync_site(connector)

        assert mapped(db.record_permissions["i-shared"]) == {
            (EntityType.GROUP, f"{SITE_ID}-3", PermissionType.OWNER),
            (EntityType.GROUP, f"{SITE_ID}-31", PermissionType.WRITE),
        }, "the link's group carries its role; the link adds no organization-wide grant"

    async def test_an_item_that_inherits_stores_no_grants_of_its_own(self, connector, api, db) -> None:
        serve_library_permissions(api, unique_items=((7, ADMIN_FOLDER_ID),))
        delta_pages(api, {None: page([file_item("i1", "plan.pdf", etag=guid_etag(INHERITING_ID))], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [site_group_grant("4", "IT Team Site Visitors", "read")])

        await sync_site(connector)

        assert db.records["i1"].inherit_permissions is True
        # Graph lists the inherited Visitors grant on the file; a copy of it would outlive its removal
        # from the folder or site, which Graph does not report on the file.
        assert db.record_permissions["i1"] == []
        assert api.calls("GET", f"/v1.0/drives/{DRIVE_ID}/items/i1/permissions") == []

    async def test_a_unique_library_gets_its_own_role_assignments_and_no_limited_access(self, connector, api, db) -> None:
        connector._site_groups_read.add(SITE_ID)  # A run lists the site's groups before it builds any grant.
        serve_library_permissions(api, unique=True, role_assignments=(
            role_assignment(sp_group(3, "IT Team Site Owners"), "Full Control"),
            role_assignment(sp_group(14, "IT editors"), "Edit", "Limited Access"),
            role_assignment(sp_user(21, "ana@contoso.com"), "Read"),
            role_assignment(sp_group(20, "Limited Access System Group For List"), "Limited Access"),
        ))
        serve_empty_delta(api)

        await sync_site(connector)

        library = db.record_groups[DRIVE_ID]
        assert library.inherit_permissions is False
        assert mapped(db.record_group_permissions[DRIVE_ID]) == {
            (EntityType.GROUP, f"{SITE_ID}-3", PermissionType.OWNER),
            (EntityType.GROUP, f"{SITE_ID}-14", PermissionType.WRITE),
            (EntityType.USER, "21", PermissionType.READ),
        }

    async def test_a_library_that_inherits_from_its_site_is_saved_as_before(self, connector, api, db) -> None:
        serve_library_permissions(api, unique=False)
        serve_empty_delta(api)

        await sync_site(connector)

        assert db.record_groups[DRIVE_ID].inherit_permissions is True
        assert db.record_group_permissions[DRIVE_ID] == []
        assert api.calls("GET", f"{LIBRARY_REST}/roleassignments") == []

    async def test_a_unique_page_gets_its_own_role_assignments(self, connector, api, db) -> None:
        connector._site_groups_read.add(SITE_ID)  # A run lists the site's groups before it builds any grant.
        serve_site(api)
        await connector._get_all_sites()
        api.on("GET", PAGES, page([site_page(SECRET_PAGE_ID, "Secret"), site_page(HOME_PAGE_ID, "Home")]))
        serve_site_pages_permissions(api, unique_items=((4, SECRET_PAGE_ID),), role_assignments_by_item={4: (
            role_assignment(sp_group(3, "Owners"), "Full Control"),
            role_assignment(sp_user(30, "bo@contoso.com"), "Read"),
        )})
        serve_empty_delta(api)

        await sync_site(connector)

        assert db.records[SECRET_PAGE_ID].inherit_permissions is False
        assert mapped(db.record_permissions[SECRET_PAGE_ID]) == {
            (EntityType.GROUP, f"{SITE_ID}-3", PermissionType.OWNER),
            (EntityType.USER, "30", PermissionType.READ),
        }
        assert db.records[HOME_PAGE_ID].inherit_permissions is True
        assert db.record_permissions[HOME_PAGE_ID] == []

    async def test_a_new_item_waits_when_the_library_permissions_cannot_be_read(
        self, connector, api, db, checkpoints
    ) -> None:
        unreadable_library(api)
        delta_pages(api, {None: page([file_item("i-new", "plan.pdf", etag=guid_etag(INHERITING_ID))],
                                     delta_link=delta_url("d1"))})
        serve_item(api, "i-new", [user_grant("u1", "ana@contoso.com", "read")])

        await sync_site(connector)

        assert "i-new" not in db.records, "an item whose access is unknown is not stored with a guess"
        assert stored_link(checkpoints).get("deltaLink") is None, "the next run reads it again"
        assert not connector._health.complete

    async def test_a_stored_item_keeps_its_access_when_the_library_permissions_cannot_be_read(
        self, connector, api, db
    ) -> None:
        unreadable_library(api)
        seed_file(db, connector, "i1", "salaries.pdf", etag="e1", xor="h1", permissions=["hr-only"])
        delta_pages(api, {None: page([file_item("i1", "salaries.pdf", etag="e1", xor="h1")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [user_grant("u2", "bo@contoso.com", "read")])

        await sync_site(connector)

        assert db.permission_updates == [], "rewriting the permissions would also rewrite the inheritance"
        assert db.record_batches == [] and db.metadata_updates == [] and db.content_updates == []
        assert db.record_permissions["i1"] == ["hr-only"]

    @pytest.mark.parametrize("stored_inherits", [False, True])
    async def test_an_edited_stored_item_keeps_its_inheritance_when_the_library_permissions_cannot_be_read(
        self, connector, api, db, checkpoints, stored_inherits
    ) -> None:
        unreadable_library(api)
        seed_file(db, connector, "i1", "salaries.pdf", etag="e1", xor="h1", permissions=["hr-only"])
        if stored_inherits:
            checkpoints.inheriting.add("records/rec-i1")
        delta_pages(api, {None: page([file_item("i1", "salaries.pdf", etag="e2", xor="h2")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [user_grant("u2", "bo@contoso.com", "read")])

        await sync_site(connector)

        assert [r.external_record_id for r in db.content_updates] == ["i1"], "the edit itself is still synced"
        assert db.records["i1"].inherit_permissions is stored_inherits
        assert db.permission_updates == []
        assert db.record_permissions["i1"] == ["hr-only"]
        assert stored_link(checkpoints).get("deltaLink") is None, "its permissions are read again next run"

    @pytest.mark.parametrize("stored_inherits", [False, True])
    async def test_a_stored_library_keeps_its_access_when_its_permissions_cannot_be_read(
        self, connector, api, db, checkpoints, stored_inherits
    ) -> None:
        unreadable_library(api)
        serve_empty_delta(api)
        db.record_groups[DRIVE_ID] = RecordGroup(
            id="lib-1", name="Documents", external_group_id=DRIVE_ID, connector_name=connector.connector_name,
            connector_id=connector.connector_id, group_type=RecordGroupType.DRIVE,
        )
        db.record_group_permissions[DRIVE_ID] = ["hr-only"]
        if stored_inherits:
            checkpoints.inheriting.add("recordGroups/lib-1")

        await sync_site(connector)

        (library, grants), = db.record_group_writes
        assert grants is None, "an empty list would remove the stored grants"
        assert library.inherit_permissions is stored_inherits
        assert db.record_group_permissions[DRIVE_ID] == ["hr-only"]

    async def test_a_new_library_does_not_inherit_when_its_permissions_cannot_be_read(self, connector, api, db) -> None:
        unreadable_library(api)
        serve_empty_delta(api)

        await sync_site(connector)

        (library, grants), = db.record_group_writes
        assert grants is None
        assert library.inherit_permissions is False

    async def test_a_unique_library_whose_role_assignments_cannot_be_read_keeps_its_stored_grants(
        self, connector, api, db
    ) -> None:
        serve_library_permissions(api, unique=True)
        api.on("GET", f"{LIBRARY_REST}/roleassignments", graph_error(500, "serverError"))
        serve_empty_delta(api)
        db.record_group_permissions[DRIVE_ID] = ["hr-only"]

        await sync_site(connector)

        (library, grants), = db.record_group_writes
        assert grants is None
        assert library.inherit_permissions is False
        assert db.record_group_permissions[DRIVE_ID] == ["hr-only"]

    async def test_an_unreadable_library_is_reported_once_per_run_not_once_per_item(
        self, connector, api, db, caplog
    ) -> None:
        unreadable_library(api)
        delta_pages(api, {None: page([file_item(f"i{n}", f"{n}.pdf") for n in range(3)], delta_link=delta_url("d1"))})
        for n in range(3):
            serve_item(api, f"i{n}", [])

        with caplog.at_level(logging.WARNING, logger="test.sharepoint"):
            await sync_site(connector)

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING and LIST_ID in r.getMessage()]
        assert len(warnings) == 1, [r.getMessage() for r in warnings]
        assert len(permission_reads(api, LIBRARY_REST)) == 1

    async def test_a_new_page_waits_when_the_page_permissions_cannot_be_read(self, connector, api, db) -> None:
        await unreadable_site_pages(connector, api)
        api.on("GET", PAGES, page([site_page(SECRET_PAGE_ID, "Secret")]))
        serve_empty_delta(api)

        await sync_site(connector)

        assert SECRET_PAGE_ID not in db.records
        assert not connector._health.complete

    async def test_a_unique_page_whose_role_assignments_cannot_be_read_waits(self, connector, api, db) -> None:
        serve_site(api)
        await connector._get_all_sites()
        api.on("GET", PAGES, page([site_page(SECRET_PAGE_ID, "Secret")]))
        serve_site_pages_permissions(api, unique_items=((4, SECRET_PAGE_ID),))
        api.on("GET", f"{SITE_PAGES_REST}/items(4)/roleassignments", graph_error(500, "serverError"))
        serve_empty_delta(api)

        await sync_site(connector)

        assert SECRET_PAGE_ID not in db.records

    async def test_a_stored_page_keeps_its_access_when_the_page_permissions_cannot_be_read(
        self, connector, api, db
    ) -> None:
        await unreadable_site_pages(connector, api)
        seed_page(db, connector, SECRET_PAGE_ID, "Secret", etag="pe1", permissions=["hr-only"])
        api.on("GET", PAGES, page([site_page(SECRET_PAGE_ID, "Secret", etag="pe1")]))
        serve_empty_delta(api)

        await sync_site(connector)

        assert db.record_batches == [], "writing the page again would also write its inheritance"
        assert db.permission_updates == [] and db.content_updates == []
        assert db.record_permissions[SECRET_PAGE_ID] == ["hr-only"]

    @pytest.mark.parametrize("stored_inherits", [False, True])
    async def test_an_edited_stored_page_keeps_its_inheritance_when_the_page_permissions_cannot_be_read(
        self, connector, api, db, checkpoints, stored_inherits
    ) -> None:
        await unreadable_site_pages(connector, api)
        seed_page(db, connector, SECRET_PAGE_ID, "Secret", etag="pe1", permissions=["hr-only"])
        if stored_inherits:
            checkpoints.inheriting.add(f"records/rec-{SECRET_PAGE_ID}")
        api.on("GET", PAGES, page([site_page(SECRET_PAGE_ID, "Secret", etag="pe2")]))
        serve_empty_delta(api)

        await sync_site(connector)

        assert [r.external_record_id for r in db.content_updates] == [SECRET_PAGE_ID]
        assert db.records[SECRET_PAGE_ID].inherit_permissions is stored_inherits
        assert db.permission_updates == [] and db.record_batches == []
        assert db.record_permissions[SECRET_PAGE_ID] == ["hr-only"]
        assert db.record_permissions[SECRET_PAGE_ID] == ["hr-only"]

    @pytest.mark.parametrize("stored_inherits", [False, True])
    async def test_a_reindexed_page_keeps_its_inheritance_when_the_page_permissions_cannot_be_read(
        self, connector, api, db, checkpoints, stored_inherits
    ) -> None:
        await unreadable_site_pages(connector, api)
        stored = seed_page(db, connector, SECRET_PAGE_ID, "Secret", etag="pe1")
        if stored_inherits:
            checkpoints.inheriting.add(f"records/rec-{SECRET_PAGE_ID}")
        api.on("GET", f"{PAGES}/{SECRET_PAGE_ID}", site_page(SECRET_PAGE_ID, "Secret", etag="pe2"))
        published_page(api, SECRET_PAGE_ID)

        page_record, _ = await connector._check_and_fetch_updated_page_record(stored)

        assert page_record.inherit_permissions is stored_inherits

    async def test_a_reindexed_page_of_a_site_without_a_name_is_titled_with_its_web_address(
        self, connector, api, db
    ) -> None:
        stored = seed_page(db, connector, HOME_PAGE_ID, "Home", etag="pe1")
        api.on("GET", f"{PAGES}/{HOME_PAGE_ID}", site_page(HOME_PAGE_ID, "Home", etag="pe2"))
        api.on("GET", f"/v1.0/sites/{SITE_ID}", {**site_payload(), "name": "", "displayName": ""})
        published_page(api, HOME_PAGE_ID)

        page_record, _ = await connector._check_and_fetch_updated_page_record(stored)

        assert page_record.record_name == "Home - eng"

    async def test_unique_permissions_are_read_once_per_library_per_run(self, connector, api, db) -> None:
        serve_library_permissions(api, unique_items=((7, ADMIN_FOLDER_ID),))
        delta_pages(api, {None: page([
            file_item("i1", "a.pdf", etag=guid_etag(ADMIN_FOLDER_ID)),
            file_item("i2", "b.pdf", etag=guid_etag(INHERITING_ID)),
        ], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])
        serve_item(api, "i2", [])

        await sync_site(connector)

        listings = [call for call in api.calls("GET", f"{LIBRARY_REST}/items") if "$filter" not in api.query(call)]
        assert len(listings) == 2, "to compare the role assignments, and again after the list of changes"

    async def test_unique_items_are_read_across_pages_and_a_throttled_page_is_retried(
        self, connector, api, db, monkeypatch
    ) -> None:
        slept: list[float] = []

        async def no_sleep(delay: float, *_: object) -> None:
            slept.append(delay)

        monkeypatch.setattr(f"{MODULE}.asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": no_sleep}))
        serve_library_permissions(api)
        second_page = [
            json_response({"error": "throttled"}, status=429, headers={"Retry-After": "3"}),
            json_response(rest_results({"Id": 9, "UniqueId": SHARED_PDF_ID, "HasUniqueRoleAssignments": True})),
        ]

        def items(request: httpx.Request) -> httpx.Response:
            if api.query(request).get("$skiptoken"):
                return api._render(second_page, request)
            return json_response(rest_results(
                {"Id": 7, "UniqueId": ADMIN_FOLDER_ID, "HasUniqueRoleAssignments": True},
                next_url=f"https://{SP_HOST}{LIBRARY_REST}/items?$skiptoken=Paged%3dTRUE%26p_ID%3d7",
            ))

        api.on("GET", f"{LIBRARY_REST}/items", items)
        api.on("GET", f"{LIBRARY_REST}/items(7)/roleassignments", rest_results())
        api.on("GET", f"{LIBRARY_REST}/items(9)/roleassignments", rest_results())
        delta_pages(api, {None: page([
            file_item("i1", "a.pdf", etag=guid_etag(ADMIN_FOLDER_ID)),
            file_item("i2", "b.pdf", etag=guid_etag(SHARED_PDF_ID)),
        ], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])
        serve_item(api, "i2", [])

        await sync_site(connector)

        assert db.records["i1"].inherit_permissions is False
        assert db.records["i2"].inherit_permissions is False, "the second page was read"
        assert 3 in slept


BOARD_FOLDER_ID = "0c0f6b9e-57d4-4f0a-9e5b-2f0f4d3c1a01"
OTHER_FOLDER_ID = "0c0f6b9e-57d4-4f0a-9e5b-2f0f4d3c1a02"
CAROL = role_assignment(sp_user(30, "carol@contoso.com"), "Read")
DAVE = role_assignment(sp_user(31, "dave@contoso.com"), "Read")


class TestPageLibraryAccess:
    """A page without permissions of its own has those of the folder it is in, else of the page library, else of the
    site: "List items and library files inherit permissions from their parent list or library."
    https://learn.microsoft.com/en-us/sharepoint/understanding-permission-levels"""

    @pytest.fixture(autouse=True)
    async def two_pages(self, connector, api) -> None:
        serve_site(api)
        await connector._get_all_sites()
        connector._site_groups_read.add(SITE_ID)  # A run lists the site's groups before it builds any grant.
        api.on("GET", PAGES, page([site_page(SECRET_PAGE_ID, "Reorg"), site_page(HOME_PAGE_ID, "Home")]))
        serve_empty_delta(api)

    @staticmethod
    async def next_run(connector) -> None:
        connector._reset_permission_caches()
        connector._site_groups_read.add(SITE_ID)
        await sync_site(connector)

    @staticmethod
    def access(db, page_id: str) -> str | set[str]:
        """Who the stored page is open to: the people granted on it, or "the site" when it inherits."""
        grants = {p.external_id for p in db.record_permissions[page_id]}
        assert not (db.inherit_edges[page_id] and grants), "one or the other, never both"
        return "the site" if db.inherit_edges[page_id] else grants

    @staticmethod
    def permission_reads(api) -> list[str]:
        return [api.path_of(r).removeprefix(SITE_PAGES_REST) for r in api.requests
                if api.path_of(r).startswith(SITE_PAGES_REST) and api.path_of(r).endswith("/roleassignments")]

    @pytest.mark.parametrize(("assignment", "holder"), [
        (CAROL, "30"),
        # Closed only for editing: the members still read every page, through the library's list.
        (role_assignment(sp_group(4, "Eng Members"), "Read"), f"{SITE_ID}-4"),
    ], ids=["closed-to-readers", "closed-for-editing"])
    async def test_pages_of_a_library_with_its_own_permissions_take_them_from_one_read(
        self, connector, api, db, assignment, holder
    ) -> None:
        serve_page_library(api, page_library_item(4, SECRET_PAGE_ID, "Reorg.aspx"), page_library_item(5, HOME_PAGE_ID, "Home.aspx"),
                           unique=True, grants={None: (assignment,)})

        await sync_site(connector)

        assert self.access(db, SECRET_PAGE_ID) == self.access(db, HOME_PAGE_ID) == {holder}
        assert self.permission_reads(api) == ["/roleassignments"], "one read for all pages, none for each"

    @pytest.mark.parametrize("place", ["Board/Reorg.aspx", "Board/2026/Q1/Reorg.aspx", "board/Reorg.aspx"])
    async def test_a_page_takes_the_permissions_of_the_folder_it_is_in(self, connector, api, db, place) -> None:
        serve_page_library(
            api, page_library_item(4, SECRET_PAGE_ID, place), page_library_item(5, HOME_PAGE_ID, "Board members/Home.aspx"),
            page_library_item(8, BOARD_FOLDER_ID, "Board", unique=True),
            page_library_item(9, OTHER_FOLDER_ID, "Board members"),
            grants={8: (CAROL,)},
        )

        await sync_site(connector)

        assert self.access(db, SECRET_PAGE_ID) == {"30"}
        assert self.access(db, HOME_PAGE_ID) == "the site", "a folder whose name only begins like the closed one"

    async def test_the_nearest_permissions_win(self, connector, api, db) -> None:
        """In a closed library: a folder open to Dave with one page that is Carol's alone, and one that follows the folder."""
        serve_page_library(
            api, page_library_item(4, SECRET_PAGE_ID, "Board/Open/Reorg.aspx", unique=True),
            page_library_item(5, HOME_PAGE_ID, "Board/Open/Home.aspx"),
            page_library_item(8, BOARD_FOLDER_ID, "Board", unique=True),
            page_library_item(9, OTHER_FOLDER_ID, "Board/Open", unique=True),
            unique=True, grants={None: (), 4: (CAROL,), 8: (), 9: (DAVE,)},
        )

        await sync_site(connector)

        assert self.access(db, SECRET_PAGE_ID) == {"30"}
        assert self.access(db, HOME_PAGE_ID) == {"31"}

    async def test_a_page_follows_its_place_and_its_library_from_run_to_run(self, connector, api, db) -> None:
        folder = page_library_item(8, BOARD_FOLDER_ID, "Board", unique=True)
        home = page_library_item(5, HOME_PAGE_ID, "Home.aspx")
        in_folder, at_the_top = (page_library_item(4, SECRET_PAGE_ID, place) for place in ("Board/Reorg.aspx", "Reorg.aspx"))
        seen = []
        for reorg, closed in ((at_the_top, False), (in_folder, False), (in_folder, True), (at_the_top, True), (at_the_top, False)):
            serve_page_library(api, reorg, home, folder, unique=closed, grants={None: (DAVE,), 8: (CAROL,)})
            await self.next_run(connector)
            seen.append((self.access(db, SECRET_PAGE_ID), self.access(db, HOME_PAGE_ID)))

        assert seen == [
            ("the site", "the site"),
            ({"30"}, "the site"),    # moved into the closed folder
            ({"30"}, {"31"}),        # the library closed as well: the folder keeps its own
            ({"31"}, {"31"}),        # moved back to the top
            ("the site", "the site"),  # the library opened again
        ]

    @pytest.mark.parametrize("closed", ["the library", "a folder"])
    async def test_permissions_that_cannot_be_read_leave_the_stored_access_and_are_asked_for_once(
        self, connector, api, db, closed
    ) -> None:
        place, holder = ("", "") if closed == "the library" else ("Board/", "/items(8)")
        third = "7f6d1b2a-0000-4000-8000-000000000003"
        serve_page_library(
            api, page_library_item(4, SECRET_PAGE_ID, f"{place}Reorg.aspx"), page_library_item(5, HOME_PAGE_ID, f"{place}Home.aspx"),
            page_library_item(6, third, f"{place}News.aspx"),
            page_library_item(8, BOARD_FOLDER_ID, "Board", unique=closed == "a folder"), unique=closed == "the library",
        )
        api.on("GET", PAGES, page([site_page(SECRET_PAGE_ID, "Reorg", etag="pe1"), site_page(HOME_PAGE_ID, "Home", etag="pe2"),
                                   site_page(third, "News")]))
        api.on("GET", f"{SITE_PAGES_REST}{holder}/roleassignments", graph_error(500, "serverError"))
        for page_id, title in ((SECRET_PAGE_ID, "Reorg"), (HOME_PAGE_ID, "Home")):
            seed_page(db, connector, page_id, title, etag="pe1", permissions=["hr-only"])

        await sync_site(connector)

        assert db.record_permissions[SECRET_PAGE_ID] == db.record_permissions[HOME_PAGE_ID] == ["hr-only"]
        assert db.permission_updates == []
        assert [r.external_record_id for r in db.content_updates] == [HOME_PAGE_ID], "the edit itself is still synced"
        assert third not in db.records, "a page whose access is unknown is not stored with a guess"
        assert self.permission_reads(api) == [f"{holder}/roleassignments"]
        assert len(connector._health.problems) == 3, connector._health.problems

    async def test_a_page_a_closed_library_did_not_list_waits(self, connector, api, db) -> None:
        """It is there, and SharePoint does not say more about it when it is asked for this page alone."""
        serve_page_library(api, page_library_item(5, HOME_PAGE_ID, "Home.aspx"), unique=True, grants={None: (CAROL,)})
        api.on("GET", f"{PAGES}/{SECRET_PAGE_ID}", site_page(SECRET_PAGE_ID, "Reorg"))
        api.on("GET", f"{SITE_PAGES_REST}/GetItemByUniqueId(guid'{SECRET_PAGE_ID}')", graph_error(403, "accessDenied"))

        await sync_site(connector)

        assert SECRET_PAGE_ID not in db.records, "whether it has permissions of its own is not known"
        assert self.access(db, HOME_PAGE_ID) == {"30"}
        assert not connector._health.complete

    async def test_a_reindexed_page_of_a_closed_library_takes_its_permissions(self, connector, api, db) -> None:
        serve_page_library(api, page_library_item(4, SECRET_PAGE_ID, "Reorg.aspx"), unique=True, grants={None: (CAROL,)})
        stored = seed_page(db, connector, SECRET_PAGE_ID, "Reorg", etag="pe1")
        api.on("GET", f"{PAGES}/{SECRET_PAGE_ID}", site_page(SECRET_PAGE_ID, "Reorg", etag="pe2"))
        published_page(api, SECRET_PAGE_ID)

        record, permissions = await connector._check_and_fetch_updated_page_record(stored)

        assert record.inherit_permissions is False
        assert mapped(permissions) == {(EntityType.USER, "30", PermissionType.READ)}


class TestSharingChanges:
    async def test_a_grant_revoked_on_an_unchanged_item_is_removed(self, connector, api, db) -> None:
        # The fake's on_new_records replaces grants, but the real one only adds them, so the
        # record must go through the replacing path for the revoked grant to go.
        seed_file(db, connector, "i1", "plan.pdf", etag="e1", xor="h1",
                  permissions=["ana-grant-revoked-at-source"])
        delta_pages(api, {None: page([file_item("i1", "plan.pdf", etag="e1", xor="h1")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [user_grant("u2", "bo@contoso.com", "read")])

        await sync_site(connector)

        assert db.record_batches == [], "an unchanged stored item must not go through on_new_records"
        (record, permissions), = db.permission_updates
        assert record.external_record_id == "i1"
        # The file inherits, so the grant revoked above it goes with the copy it used to hold.
        assert permissions == [] and record.inherit_permissions is True
        assert db.content_updates == [] and db.metadata_updates == []

    async def test_the_delta_asks_graph_for_sharing_only_changes(self, connector, api, db) -> None:
        serve_empty_delta(api)

        await sync_site(connector)

        (request,) = api.calls("GET", delta_path())
        assert request.headers["Prefer"] == "deltashowsharingchanges"


class TestPrincipalMapping:
    async def test_an_m365_owners_grant_reaches_only_the_group_owners(self, connector, api, db) -> None:
        api.on("GET", f"/v1.0/groups/{M365_GROUP_ID}/owners", page([user_member("u-owner", "olu@contoso.com")]))
        serve_library_permissions(api, unique_items=((7, ADMIN_FOLDER_ID), (9, SHARED_PDF_ID)))
        owners = {"LoginName": f"c:0o.c|federateddirectoryclaimprovider|{M365_GROUP_ID}_o", "Title": "IT Team Site Owners",
                  "PrincipalType": 4}
        members = {"LoginName": f"c:0o.c|federateddirectoryclaimprovider|{M365_GROUP_ID}", "Title": "IT Team Site Members",
                   "PrincipalType": 4}
        api.on("GET", f"{LIBRARY_REST}/items(7)/roleassignments", rest_results(
            role_assignment(owners, "Full Control"), role_assignment(members, "Edit")))
        api.on("GET", f"{LIBRARY_REST}/items(9)/roleassignments", rest_results(role_assignment(owners, "Full Control")))
        delta_pages(api, {None: page([file_item("i1", "a.pdf", etag=guid_etag(ADMIN_FOLDER_ID)),
                                      file_item("i2", "b.pdf", etag=guid_etag(SHARED_PDF_ID))], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])
        serve_item(api, "i2", [])

        await sync_site(connector)

        assert mapped(db.record_permissions["i1"]) == {
            (EntityType.USER, "u-owner", PermissionType.OWNER),
            (EntityType.GROUP, M365_GROUP_ID, PermissionType.WRITE),
        }
        assert mapped(db.record_permissions["i2"]) == {(EntityType.USER, "u-owner", PermissionType.OWNER)}
        assert len(api.calls("GET", f"/v1.0/groups/{M365_GROUP_ID}/owners")) == 1, "owners are read once per run"

    async def test_an_owners_named_group_link_identity_keeps_all_its_members(self, connector, api, db) -> None:
        """A security group named "... Owners" in a link's grantees is the group, not an M365 group's owners."""
        api.on("GET", "/v1.0/groups/sec-1", {"id": "sec-1", "groupTypes": []})
        serve_item(api, "i1", [{"id": "p-link", "roles": ["read"], "link": {"scope": "users", "type": "view"},
                                "grantedToIdentitiesV2": [{"group": {"id": "sec-1", "displayName": "Data Owners"}}]}])

        permissions = await connector._get_item_permissions(SITE_ID, DRIVE_ID, "i1")

        assert mapped(permissions) == {(EntityType.GROUP, "sec-1", PermissionType.READ)}
        assert not api.calls("GET", "/v1.0/groups/sec-1/owners")

    async def test_a_site_group_holding_everyone_also_grants_the_claims_group(self, connector, api, db) -> None:
        serve_site(api)
        api.on("GET", GROUPS_DELTA, page([], delta_link=groups_delta_url("D1")))
        api.on("GET", "/v1.0/groups", page([]))
        api.on("GET", f"{SITE_REST}/sitegroups", rest_users({"Id": 4, "Title": "Visitors"}, {"Id": 7, "Title": "Designers"}))
        api.on("GET", f"{SITE_REST}/sitegroups/GetById(4)/users", rest_users(
            {"Id": 2, "Title": "Everyone except external users", "LoginName": EEEU_CLAIM, "PrincipalType": 4}))
        api.on("GET", f"{SITE_REST}/sitegroups/GetById(7)/users", rest_users(
            {"Id": 11, "Title": "Ana", "Email": "ana@contoso.com", "PrincipalType": 1, "LoginName": "i:0#.f|membership|ana"}))
        await connector._sync_user_groups()
        api.on("GET", f"{SITE_REST}/roleassignments", rest_users(
            role_assignment(sp_group(4, "Visitors"), "Read"), role_assignment(sp_group(7, "Designers"), "Edit")))

        permissions = await connector._get_site_permissions(SITE_ID)

        assert db.user_groups[f"{SITE_ID}-4"] == []
        # The claim's group, not the PipesHub organization: a guest or an outsider in the org is not "everyone
        # except external users" of the Microsoft tenant.
        assert mapped(permissions) == {
            (EntityType.GROUP, f"{SITE_ID}-4", PermissionType.READ),
            (EntityType.GROUP, "sharepoint-everyone-except-external", PermissionType.READ),
            (EntityType.GROUP, f"{SITE_ID}-7", PermissionType.WRITE),
        }

    async def test_a_directory_role_tenant_claim_expands_to_its_members(self, connector, api, db) -> None:
        serve_site(api)
        await connector._get_all_sites()
        api.on("GET", f"/v1.0/directoryObjects/{ADMIN_ROLE_ID}",
               {"@odata.type": "#microsoft.graph.directoryRole", "id": ADMIN_ROLE_ID, "displayName": "Global Administrator"})
        api.on("GET", f"/v1.0/directoryRoles/{ADMIN_ROLE_ID}/members", page([user_member("u-admin", "root@contoso.com")]))
        api.on("GET", f"/v1.0/directoryObjects/{SECURITY_GROUP_ID}",
               {"@odata.type": "#microsoft.graph.group", "id": SECURITY_GROUP_ID, "displayName": "Finance"})
        api.on("GET", f"{SITE_REST}/roleassignments", rest_users(
            role_assignment({"LoginName": f"c:0t.c|tenant|{ADMIN_ROLE_ID}", "Title": "Global Administrator",
                             "PrincipalType": 4}, "Edit"),
            role_assignment({"LoginName": f"c:0t.c|tenant|{SECURITY_GROUP_ID}", "Title": "Finance", "PrincipalType": 4},
                            "Edit"),
        ))

        permissions = await connector._get_site_permissions(SITE_ID)

        assert mapped(permissions) == {
            (EntityType.USER, "u-admin", PermissionType.WRITE),
            (EntityType.GROUP, SECURITY_GROUP_ID, PermissionType.WRITE),
        }

    async def test_a_directory_role_in_a_site_group_is_saved_as_its_members(self, connector, api, db) -> None:
        serve_site(api)
        api.on("GET", GROUPS_DELTA, page([], delta_link=groups_delta_url("D1")))
        api.on("GET", "/v1.0/groups", page([]))
        api.on("GET", f"/v1.0/directoryObjects/{ADMIN_ROLE_ID}",
               {"@odata.type": "#microsoft.graph.directoryRole", "id": ADMIN_ROLE_ID})
        api.on("GET", f"/v1.0/directoryRoles/{ADMIN_ROLE_ID}/members", page([user_member("u-admin", "root@contoso.com")]))
        api.on("GET", f"{SITE_REST}/sitegroups", rest_users({"Id": 3, "Title": "Site Owners"}))
        api.on("GET", f"{SITE_REST}/sitegroups/GetById(3)/users", rest_users(
            {"LoginName": f"c:0t.c|tenant|{ADMIN_ROLE_ID}", "Title": "Global Administrator", "PrincipalType": 4}))

        await connector._sync_user_groups()

        assert db.user_groups[f"{SITE_ID}-3"] == ["root@contoso.com"]

    async def test_a_directory_role_whose_type_cannot_be_read_keeps_the_stored_members(self, connector, api, db) -> None:
        """Taken for a group, the role is answered 404 and would be saved as a deleted group: with nobody in it."""
        serve_site(api)
        api.on("GET", GROUPS_DELTA, page([], delta_link=groups_delta_url("D1")))
        api.on("GET", "/v1.0/groups", page([]))
        api.on("GET", f"/v1.0/directoryObjects/{ADMIN_ROLE_ID}", graph_error(500, "generalException"))
        api.on("GET", f"/v1.0/groups/{ADMIN_ROLE_ID}/transitiveMembers", graph_error(404, "Request_ResourceNotFound"))
        api.on("GET", f"{SITE_REST}/sitegroups", rest_users({"Id": 3, "Title": "Site Owners"}))
        api.on("GET", f"{SITE_REST}/sitegroups/GetById(3)/users", rest_users(
            {"LoginName": f"c:0t.c|tenant|{ADMIN_ROLE_ID}", "Title": "Global Administrator", "PrincipalType": 4}))
        db.user_groups[f"{SITE_ID}-3"] = ["root@contoso.com"]

        await connector._sync_user_groups()

        assert db.user_groups[f"{SITE_ID}-3"] == ["root@contoso.com"]
        assert not connector._health.complete, "the run says the group's members were not read"

    async def test_a_failed_directory_type_lookup_leaves_the_grants_unknown_and_is_not_remembered(
        self, connector, api
    ) -> None:
        serve_site(api)
        await connector._get_all_sites()
        api.on("GET", f"/v1.0/directoryObjects/{ADMIN_ROLE_ID}", graph_error(500, "generalException"))
        api.on("GET", f"/v1.0/directoryRoles/{ADMIN_ROLE_ID}/members", page([user_member("u-admin", "root@contoso.com")]))
        api.on("GET", f"{SITE_REST}/roleassignments", rest_users(
            role_assignment({"LoginName": f"c:0t.c|tenant|{ADMIN_ROLE_ID}", "Title": "Global Administrator",
                             "PrincipalType": 4}, "Edit")))

        assert await connector._get_site_permissions(SITE_ID) is None, "None keeps the stored grants"

        api.on("GET", f"/v1.0/directoryObjects/{ADMIN_ROLE_ID}",
               {"@odata.type": "#microsoft.graph.directoryRole", "id": ADMIN_ROLE_ID})
        permissions = await connector._get_site_permissions(SITE_ID)

        assert mapped(permissions) == {(EntityType.USER, "u-admin", PermissionType.WRITE)}

    async def test_a_security_group_is_still_read_when_the_app_may_not_look_up_directory_objects(
        self, connector, api, db
    ) -> None:
        serve_site(api)
        api.on("GET", GROUPS_DELTA, page([], delta_link=groups_delta_url("D1")))
        api.on("GET", "/v1.0/groups", page([]))
        api.on("GET", f"/v1.0/directoryObjects/{SECURITY_GROUP_ID}", graph_error(403, "Authorization_RequestDenied"))
        api.on("GET", f"/v1.0/groups/{SECURITY_GROUP_ID}/transitiveMembers", page([user_member("u1", "ana@contoso.com")]))
        api.on("GET", f"{SITE_REST}/sitegroups", rest_users({"Id": 3, "Title": "Site Owners"}))
        api.on("GET", f"{SITE_REST}/sitegroups/GetById(3)/users", rest_users(
            {"LoginName": f"c:0t.c|tenant|{SECURITY_GROUP_ID}", "Title": "Finance", "PrincipalType": 4}))

        await connector._sync_user_groups()

        assert db.user_groups[f"{SITE_ID}-3"] == ["ana@contoso.com"]
        assert connector._health.complete


class TestGuests:
    async def test_users_carry_whether_the_directory_lists_them_as_guests(self, connector, api, db) -> None:
        api.on("GET", "/v1.0/users", page([
            {"id": "u1", "displayName": "Ana", "mail": "ana@contoso.com", "accountEnabled": True, "userType": "Member"},
            {"id": "u2", "displayName": "Bob", "mail": "bob@partner.com", "accountEnabled": True, "userType": "Guest"},
        ]))

        await connector._sync_users()

        assert {u.email: u.is_guest for u in db.app_users} == {"ana@contoso.com": False, "bob@partner.com": True}
        (request,) = api.calls("GET", "/v1.0/users")
        assert "userType" in api.query(request)["$select"].split(",")

    async def test_a_guest_is_in_neither_tenant_wide_claim_group(self, connector, api, db) -> None:
        # Microsoft's pages disagree on whether guests hold the Everyone claim (it turns on tenant age and the
        # ShowEveryoneClaim setting, which Graph does not expose), so a guest is left out of both groups.
        db.user_groups["sharepoint-everyone"] = ["ana@contoso.com", "bob@partner.com"]
        api.on("GET", "/v1.0/users", page([
            {"id": "u1", "displayName": "Ana", "mail": "ana@contoso.com", "accountEnabled": True, "userType": "Member"},
            {"id": "u2", "displayName": "Bob", "mail": "bob@partner.com", "accountEnabled": True, "userType": "Guest"},
        ], count=2))

        await connector._sync_users()

        assert db.user_groups["sharepoint-everyone"] == ["ana@contoso.com"], "the stored membership is replaced"
        assert db.user_groups["sharepoint-everyone-except-external"] == ["ana@contoso.com"]


class TestRunSafety:
    async def test_a_batch_the_database_refuses_keeps_the_delta_token(self, connector, api, db, checkpoints, monkeypatch) -> None:
        delta_pages(api, {None: page([file_item("i1", "plan.pdf")], delta_link=delta_url("d1"))})

        async def refuse(_records: list, **_: object) -> None:
            raise RuntimeError("database unavailable")

        monkeypatch.setattr(db, "on_new_records", refuse)

        with pytest.raises(RuntimeError, match="database unavailable"):
            await sync_site(connector)

        assert stored_link(checkpoints).get("deltaLink") is None, "the token never moves past what was not stored"

    async def test_a_library_missing_from_the_listing_is_removed_only_after_graph_says_it_is_gone(
        self, connector, api, db, checkpoints
    ) -> None:
        other = "b!drive-2"
        api.on("GET", drive_path(), page([drive_payload(), drive_payload(other, "Archive")]))
        serve_library_permissions(api, drive_id=other)
        delta_pages(api, {None: page([], delta_link=delta_url("d1"))})
        api.on("GET", f"{delta_path(other)}", page([], delta_link=delta_url("d2", other)))
        await sync_site(connector)
        api.on("GET", drive_path(), page([drive_payload()]))
        api.on("GET", f"/v1.0/drives/{other}", {"id": other})

        await sync_site(connector)

        assert db.deleted_groups == [] and other in db.record_groups, "still there at the source: kept"
        api.on("GET", f"/v1.0/drives/{other}", graph_error(404, "itemNotFound"))

        await sync_site(connector)

        assert other not in db.record_groups

    async def test_a_deleted_folder_takes_what_is_under_it(self, connector, api, db) -> None:
        folder = seed_file(db, connector, "f1", "Reports", etag="e1")
        folder.is_file = False
        child = seed_file(db, connector, "c1", "q1.pdf")
        child.parent_external_record_id = "f1"
        delta_pages(api, {None: page([deleted_item("f1")], delta_link=delta_url("d1"))})

        await sync_site(connector)

        assert "f1" not in db.records and "c1" not in db.records

    async def test_a_run_that_could_not_read_a_site_is_no_success_and_tells_the_admin(self, connector, api, db) -> None:
        serve_site(api)
        api.on("GET", "/v1.0/users", page([{"id": "u1", "displayName": "Ana", "mail": "ana@contoso.com", "accountEnabled": True}], count=1))
        api.on("GET", GROUPS_DELTA, page([], delta_link=groups_delta_url("D1")))
        api.on("GET", "/v1.0/groups", page([]))
        api.on("GET", f"{SITE_REST}/sitegroups", rest_users())
        api.on("GET", f"{SITE_REST}/roleassignments", rest_users())
        api.on("GET", drive_path(), graph_error(403, "accessDenied"))

        with left_out(connector, "libraries of site"):
            await connector.run_sync()
        await asyncio.gather(*connector._background_tasks)

        assert [n["title"] for n in connector._notification_service.sent] == ["SharePoint sync could not read everything"]

    async def test_a_disabled_account_is_left_out_of_group_members_and_grants(self, connector, api, db) -> None:
        api.on("GET", "/v1.0/users", page([
            {"id": "u1", "displayName": "Ana", "mail": "ana@contoso.com", "accountEnabled": True, "userType": "Member"},
            {"id": "u2", "displayName": "Bo", "mail": "bo@contoso.com", "accountEnabled": False, "userType": "Member"},
        ], count=2))
        await connector._sync_users()
        serve_groups_delta(api, {None: page([{"id": "g1"}], delta_link=groups_delta_url("D1"))})
        api.on("GET", "/v1.0/groups", page([{"id": "g1", "displayName": "Eng"}]))
        api.on("GET", "/v1.0/groups/g1/transitiveMembers", page([user_member("u1", "ana@contoso.com"),
                                                                 user_member("u2", "bo@contoso.com")]))

        await connector._sync_azure_ad_groups()

        assert db.user_groups["g1"] == ["ana@contoso.com"]
        assert db.user_groups["sharepoint-everyone-except-external"] == ["ana@contoso.com"]
        grant = await connector._sharepoint_principal_permissions(sp_user(9, "bo@contoso.com"), PermissionType.READ, SITE_ID)
        assert grant == []


class TestDeletedAccountsUnread:
    """SharePoint names people by address alone. Until Microsoft's deleted accounts are known, an address may still be
    a deleted account's, so no such grant is written: a run that could not ask has given nobody named that access."""

    DELETED = "/v1.0/directory/deletedItems/graph.user"

    @pytest.fixture
    def named_by_address(self, connector, api, db, monkeypatch) -> SharePointConnector:
        serve_eng_and_ops(api)
        api.on("GET", f"{SITE_REST}/roleassignments", rest_users(role_assignment(sp_user(11, "ana@contoso.com"), "Read")))
        save = db.on_new_app_users

        async def on_new_app_users(users: list) -> None:  # as the processor: the accounts are admitted first
            await connector.source_accounts.before_link(users, lambda: save(users))

        monkeypatch.setattr(db, "on_new_app_users", on_new_app_users)
        monkeypatch.setattr(f"{MODULE}.asyncio.sleep", AsyncMock())
        return connector

    @staticmethod
    def readers(db) -> list[str]:
        return [p.email for p in db.record_group_permissions.get(SITE_ID, [])]

    async def test_a_run_that_could_not_ask_says_so_and_the_next_one_that_can_gives_the_access(
        self, named_by_address, api, db
    ) -> None:
        api.on("GET", self.DELETED, graph_error(403, "accessDenied"))

        with left_out(named_by_address, "list of deleted accounts"):
            await named_by_address.run_sync()

        assert self.readers(db) == []
        await asyncio.gather(*named_by_address._background_tasks)
        notices = [n for n in named_by_address._notification_service.sent if "could not read everything" in n["title"]]
        assert len(notices) == 1 and "get no access" in notices[0]["message"]

        api.on("GET", self.DELETED, page([]))
        delta_pages(api, {None: page([root_item()], delta_link=delta_url("d1")), "d1": page([], delta_link=delta_url("d1"))})
        api.on("GET", delta_path(OPS_DRIVE), page([], delta_link=delta_url("o1", OPS_DRIVE)))
        await named_by_address.run_sync()
        assert self.readers(db) == ["ana@contoso.com"]

    async def test_one_bad_answer_does_not_cost_the_first_run_its_access(self, named_by_address, api, db) -> None:
        api.on("GET", self.DELETED, [graph_error(500, "generalException"), page([])])

        await named_by_address.run_sync()

        assert self.readers(db) == ["ana@contoso.com"]

    async def test_without_a_licence_no_access_is_read_so_nothing_is_missed(self, named_by_address, api, db, monkeypatch) -> None:
        api.on("GET", self.DELETED, graph_error(403, "accessDenied"))
        monkeypatch.setattr(db, "skips_permission_writes", AsyncMock(return_value=True))

        await named_by_address.run_sync()


class TestPageContent:
    async def test_images_and_list_web_parts_are_labelled_not_fetched(self, connector, api) -> None:
        serve_site(api)
        webpart = '{"properties": {"selectedListId": "list-9"}, "serverProcessedContent": {"searchablePlainTexts": {"listTitle": "Salaries <b>2026</b>"}}}'
        canvas = (f"<div><p>Hello</p><img src=\"/sites/eng/Shared Documents/secret.png\"/>"
                  f"<div data-sp-webpartdata='{webpart}'></div></div>")
        api.on("GET", f"{SITE_REST}/GetFileById('pg1')/ListItemAllFields", rest_body({"CanvasContent1": canvas, "Title": "Home", "OData__UIVersionString": "1.0", "OData__ModerationStatus": 0}))

        html = await connector._get_page_content(SITE_ID, "pg1")

        assert "Hello" in html and "[image: secret.png]" in html
        assert "[embedded list: Salaries &lt;b&gt;2026&lt;/b&gt;]" in html
        fetched = [r.url.path for r in api.requests if r.url.host == SP_HOST]
        assert not any("GetFileByServerRelativeUrl" in p or "lists(guid" in p for p in fetched)


class TestConnectionCheck:
    async def test_the_check_fails_when_the_app_cannot_read_sites(self, connector, api) -> None:
        api.on("GET", "/v1.0/sites", graph_error(403, "accessDenied"))

        assert await connector.test_connection_and_access() is False

    async def test_the_check_passes_when_graph_and_sharepoint_answer(self, connector, api) -> None:
        api.on("GET", "/v1.0/sites", page([]))
        api.on("GET", "/_api/web/roleassignments", rest_users())
        api.on("GET", f"{SITE_REST}/roleassignments", rest_users())

        assert await connector.test_connection_and_access() is True


RECORDS, RECORD_GROUPS, USER_GROUPS = (
    CollectionNames.RECORDS.value, CollectionNames.RECORD_GROUPS.value, CollectionNames.GROUPS.value,
)
OPS_ID = f"{SP_HOST},{'3' * 32},{'4' * 32}"
OPS_URL = f"https://{SP_HOST}/sites/ops"
OPS_REST = "/sites/ops/_api/web"
OPS_DRIVE = "b!drive-ops"
OPS_ROOT = "root-ops"


def stored_nodes(db: FakeRecordsDb) -> set[str]:
    return (
        {f"{RECORDS}/{k}" for k in db.records}
        | {f"{RECORD_GROUPS}/{k}" for k in db.record_groups}
        | {f"{USER_GROUPS}/{k}" for k in db.user_groups}
    )


async def run_full_sync(connector: SharePointConnector, db: FakeRecordsDb, checkpoints: FakeCheckpointStore) -> set[str]:
    """Run ``run_sync`` as a full sync runs: its sync points deleted first, as the event service
    does, then the sync runner's sweep. Returns the stored nodes the run took away: those it deleted,
    and those the sweep unlinks because it neither wrote nor noted them kept (the sweep unlinks
    nothing when the run reports itself incomplete).

    The fake db notes each record, record group and user group written, as the real processor does
    (a record also notes its record group), and what the connector notes kept.
    """
    for key in [k for k, v in checkpoints.sync_points.items() if not v.get("keepOnFullSync")]:
        del checkpoints.sync_points[key]
    before = stored_nodes(db)
    seen = FullSyncSeen()

    def note(collection: str, node_id: str | None) -> None:
        if node_id:
            seen.add(collection, node_id)

    def note_record(record: Any) -> None:  # noqa: ANN401
        note(RECORDS, record.external_record_id)
        note(RECORD_GROUPS, record.external_record_group_id)

    def wrap(name: str, mark: Any) -> Any:  # noqa: ANN401
        original = getattr(db, name, None)

        async def write(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            result = await original(*args, **kwargs) if original else None
            mark(*args)
            return result

        return write

    async def note_kept_record_group(connector_id: str, external_group_id: str) -> None:
        # As the real processor: a record group that is not stored is not noted.
        if external_group_id in db.record_groups:
            await FakeRecordsDb.note_kept_record_group(db, connector_id, external_group_id)
            note(RECORD_GROUPS, external_group_id)

    def note_kept_records(connector_id: str, record_ids: list[str]) -> None:
        for record in db.records.values():
            if record.id in record_ids:
                note(RECORDS, record.external_record_id)

    def matches(node: dict[str, Any], filters: dict[str, Any]) -> bool:
        return all(node.get(key) == getattr(value, "value", value) for key, value in filters.items())

    async def get_nodes_by_filters(
        collection: str, filters: dict[str, Any], return_fields: list[str] | None = None, **_: object,
    ) -> list[dict[str, Any]]:
        if collection == RECORD_GROUPS:
            nodes = [{**group.to_arango_base_record_group(), "isDeletedAtSource": group.is_deleted_at_source}
                     for group in db.record_groups.values()]
        elif collection == USER_GROUPS:
            nodes = [{"externalGroupId": k, "connectorId": connector.connector_id} for k in db.user_groups]
        else:
            nodes = []
        return [node for node in nodes if matches(node, filters)]

    patches = {
        "on_new_records": wrap("on_new_records", lambda items: [note_record(r) for r, _ in items]),
        "on_record_metadata_update": wrap("on_record_metadata_update", note_record),
        "on_record_content_update": wrap("on_record_content_update", lambda r, *_: note_record(r)),
        "on_updated_record_permissions": wrap("on_updated_record_permissions", lambda r, *_: note_record(r)),
        "on_new_record_groups": wrap("on_new_record_groups", lambda gs: [note(RECORD_GROUPS, g.external_group_id) for g, _ in gs]),
        "on_new_user_groups": wrap("on_new_user_groups", lambda gs: [note(USER_GROUPS, g.source_user_group_id) for g, _ in gs]),
        "note_kept_user_group": wrap("note_kept_user_group", lambda _c, group_id: note(USER_GROUPS, group_id)),
        "note_kept_record_group": note_kept_record_group,
        "note_kept_user_groups": lambda c, gs: [note(USER_GROUPS, g.source_user_group_id) for g in gs],
        "note_kept_records": note_kept_records,
        "get_nodes_by_filters": get_nodes_by_filters,
        "full_sync_running": lambda connector_id: True,
        "begin_full_sync_run": lambda connector_id: seen,
        "end_full_sync_run": lambda connector_id, run: None,
    }
    for name, patch in patches.items():
        setattr(db, name, patch)
    graph = AsyncMock()
    graph.get_document.return_value = {"id": connector.connector_id, "status": AppStatus.FULL_SYNCING.value}
    graph.unlink_nodes_missed_by_full_sync.return_value = (0, True)
    try:
        await run_sync_task(connector, connector.connector_id, graph, logging.getLogger("test.full_sync"),
                            start_status=AppStatus.FULL_SYNCING.value)
    except SharePointSyncIncomplete:
        pass
    finally:
        for name in patches:
            delattr(db, name)
    still_stored = stored_nodes(db)
    if not graph.unlink_nodes_missed_by_full_sync.await_count:
        return before - still_stored
    by_collection = graph.unlink_nodes_missed_by_full_sync.await_args.args[1]
    return (before - still_stored) | {
        node for node in before & still_stored
        if node.partition("/")[2] not in by_collection.get(node.partition("/")[0], set())
    }


def ops_root_item() -> dict:
    return {**root_item(), "id": OPS_ROOT, "parentReference": {"driveId": OPS_DRIVE}}


def ops_file(item_id: str, name: str) -> dict:
    item = file_item(item_id, name, parent_id=OPS_ROOT)
    item["parentReference"]["driveId"] = OPS_DRIVE
    return item


def serve_eng_and_ops(api) -> None:
    """Eng (the root site): its library with i1, i2, i-old, pages pg1, pg2, pg-old and the site group
    Eng Members. Ops (listed by Graph): its library with o1 and the site group Ops Members. Entra
    groups g1 and g-old. Every route a full sync reads, as the tenant stands before anything changes."""
    api.on("GET", "/v1.0/users", page([{"id": "u1", "displayName": "Ana", "mail": "ana@contoso.com",
                                         "accountEnabled": True}], count=1))
    api.on("GET", GROUPS_DELTA, page([], delta_link=groups_delta_url("D1")))
    api.on("GET", "/v1.0/groups", page([{"id": "g1", "displayName": "Eng"}, {"id": "g-old", "displayName": "Old"}]))
    serve_group(api, "g1", [user_member("u1", "ana@contoso.com")])
    serve_group(api, "g-old", [user_member("u1", "ana@contoso.com")])

    api.on("GET", "/v1.0/sites", page([site_payload(OPS_ID, OPS_URL, "ops")]))
    api.on("GET", f"/v1.0/sites/{SITE_ID}", site_payload())
    api.on("GET", f"/v1.0/sites/{OPS_ID}", site_payload(OPS_ID, OPS_URL, "ops"))
    for site_id in (SITE_ID, OPS_ID):
        api.on("GET", f"/v1.0/sites/{site_id}/sites", page([]))
    for rest, group_id, title in ((SITE_REST, 5, "Eng Members"), (OPS_REST, 6, "Ops Members")):
        api.on("GET", f"{rest}/roleassignments", rest_users(role_assignment(sp_group(group_id, title), "Edit")))
        api.on("GET", f"{rest}/sitegroups", rest_users(sp_group(group_id, title)))
        api.on("GET", f"{rest}/sitegroups/GetById({group_id})/users", rest_users(sp_user(11, "ana@contoso.com")))

    delta_pages(api, {None: page([root_item(), file_item("i1", "plan.pdf"), file_item("i2", "budget.pdf"),
                                  file_item("i-old", "old.pdf")], delta_link=delta_url("d1"))})
    for item_id, name in (("i1", "plan.pdf"), ("i2", "budget.pdf"), ("i-old", "old.pdf")):
        serve_item(api, item_id, [])
        # The item as Graph returns it: a stored file left out of a complete listing is probed by this read.
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/{item_id}",
               {**file_item(item_id, name), "@microsoft.graph.downloadUrl": f"https://download.example/{item_id}"})
    api.on("GET", PAGES, page([site_page("pg1", "Home"), site_page("pg2", "News"), site_page("pg-old", "Old")]))
    for page_id, title in (("pg1", "Home"), ("pg2", "News"), ("pg-old", "Old")):
        api.on("GET", f"{PAGES}/{page_id}", site_page(page_id, title))

    api.on("GET", drive_path(OPS_ID), page([drive_payload(OPS_DRIVE, "Ops Docs")]))
    api.on("GET", f"/v1.0/drives/{OPS_DRIVE}/root", ops_root_item())
    serve_library_permissions(api, drive_id=OPS_DRIVE)
    api.on("GET", delta_path(OPS_DRIVE, OPS_ID), page([ops_root_item(), ops_file("o1", "ops.pdf")],
                                                      delta_link=delta_url("o1", OPS_DRIVE)))
    serve_item(api, "o1", [], drive_id=OPS_DRIVE)
    api.on("GET", f"/v1.0/sites/{OPS_ID}/pages", page([]))


def delete_the_really_gone(api) -> None:
    """i-old, pg-old and g-old are deleted at the source: gone from every listing, and Graph answers 404."""
    delta_pages(api, {None: page([root_item(), file_item("i1", "plan.pdf"), file_item("i2", "budget.pdf")],
                                 delta_link=delta_url("d2"))})
    api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/i-old", graph_error(404, "itemNotFound"))
    api.on("GET", PAGES, page([site_page("pg1", "Home"), site_page("pg2", "News")]))
    api.on("GET", f"{PAGES}/pg-old", graph_error(404, "itemNotFound"))
    api.on("GET", "/v1.0/groups", page([{"id": "g1", "displayName": "Eng"}]))


class TestFullSyncUnlinksOnlyWhatIsGone:
    """A full sync unlinks every stored node it neither writes nor notes kept. A node still in
    SharePoint must not lose its links because the sync left it out; what is really gone at the
    source still does.

    Each scenario: a first sync stores the Eng and Ops sites with their libraries, files, pages and
    site groups, and the Entra groups g1 and g-old. Before the full sync i-old, pg-old and g-old are
    deleted at the source: they are really gone, and must still be unlinked.
    """

    REALLY_GONE = {f"{RECORDS}/i-old", f"{RECORDS}/pg-old", f"{USER_GROUPS}/g-old"}
    OPS_LIBRARY = {f"{RECORD_GROUPS}/{OPS_DRIVE}", f"{RECORDS}/{OPS_DRIVE}:root:{OPS_ROOT}", f"{RECORDS}/o1"}
    OPS_SITE = {f"{RECORD_GROUPS}/{OPS_ID}", f"{USER_GROUPS}/{OPS_ID}-6"} | OPS_LIBRARY

    @pytest.fixture(autouse=True)
    def no_retry_owed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # An incomplete full sync leaves the connector id in this module-level set for the rest of the process.
        monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())

    @pytest.fixture
    async def seeded(self, connector, api, db) -> SharePointConnector:
        serve_eng_and_ops(api)
        await connector.run_sync()
        assert self.OPS_SITE | self.REALLY_GONE | {f"{RECORDS}/i2", f"{RECORDS}/pg2"} <= stored_nodes(db)
        delete_the_really_gone(api)
        return connector

    async def test_a_full_sync_that_reads_everything_unlinks_only_what_is_gone(self, seeded, db, checkpoints) -> None:
        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert seeded.full_sync_coverage().complete is True
        assert unlinked == self.REALLY_GONE

    async def test_a_site_and_library_graph_says_are_gone_are_unlinked(self, seeded, api, db, checkpoints) -> None:
        api.on("GET", "/v1.0/sites", page([]))
        api.on("GET", f"/v1.0/sites/{OPS_ID}", graph_error(404, "itemNotFound"))
        api.on("GET", f"/v1.0/drives/{OPS_DRIVE}", graph_error(404, "itemNotFound"))

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert unlinked == self.REALLY_GONE | self.OPS_SITE

    async def test_a_site_the_app_can_no_longer_list_keeps_its_links(self, seeded, api, db, checkpoints) -> None:
        """Sites.Selected access withdrawn, or a site the listing lags on: Graph still has the site (403, not 404)."""
        api.on("GET", "/v1.0/sites", page([]))
        api.on("GET", f"/v1.0/sites/{OPS_ID}", graph_error(403, "accessDenied"))

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert unlinked - self.REALLY_GONE == set()
        assert unlinked & self.REALLY_GONE == self.REALLY_GONE

    async def test_a_library_missing_from_the_listing_that_graph_still_has_keeps_its_links(
        self, seeded, api, db, checkpoints
    ) -> None:
        api.on("GET", drive_path(OPS_ID), page([]))

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert unlinked - self.REALLY_GONE == set()
        assert unlinked & self.REALLY_GONE == self.REALLY_GONE

    async def test_a_library_the_drive_filter_now_excludes_is_not_kept(self, seeded, api, db, checkpoints) -> None:
        ops_library_url = seeded._normalize_document_library_url(drive_payload(OPS_DRIVE, "Ops Docs")["webUrl"])
        seeded.config_service.config["filters"] = {"sync": {"values": {
            "drive_ids": {"operator": "not_in", "value": [ops_library_url], "type": "multiselect"},
        }}}
        api.on("GET", drive_path(OPS_ID), page([]))

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert self.OPS_LIBRARY <= unlinked
        assert OPS_DRIVE not in db.kept_record_groups

    async def test_every_stored_record_of_a_kept_library_is_noted_past_the_first_page(
        self, seeded, api, db, checkpoints, monkeypatch
    ) -> None:
        monkeypatch.setattr(
            "app.connectors.sources.microsoft.sharepoint_online.connector.KEPT_RECORDS_PAGE_SIZE", 1,
        )
        api.on("GET", drive_path(OPS_ID), page([]))
        assert len([r for r in db.records.values() if r.external_record_group_id == OPS_DRIVE]) > 1, (
            "more than one page at a page size of 1"
        )

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert unlinked == self.REALLY_GONE, "every record of the kept library is noted kept, not only the first page"

    @staticmethod
    def filter_libraries(connector: SharePointConnector, operator: str, names: list[str]) -> None:
        urls = [connector._normalize_document_library_url(drive_payload(DRIVE_ID, name)["webUrl"]) for name in names]
        connector.config_service.config["filters"] = {"sync": {"values": {
            "drive_ids": {"operator": operator, "value": urls, "type": "multiselect"},
        }}}

    async def test_a_kept_sites_library_the_drive_filter_now_excludes_is_not_kept(
        self, seeded, api, db, checkpoints
    ) -> None:
        self.filter_libraries(seeded, "not_in", ["Ops Docs"])
        api.on("GET", "/v1.0/sites", page([]))
        api.on("GET", f"/v1.0/sites/{OPS_ID}", graph_error(403, "accessDenied"))

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert unlinked == self.REALLY_GONE | self.OPS_LIBRARY
        assert OPS_ID in db.kept_record_groups
        assert OPS_DRIVE not in db.kept_record_groups

    async def test_a_kept_sites_library_the_drive_filter_includes_is_kept(self, seeded, api, db, checkpoints) -> None:
        self.filter_libraries(seeded, "in", ["Documents", "Ops Docs"])
        api.on("GET", "/v1.0/sites", page([]))
        api.on("GET", f"/v1.0/sites/{OPS_ID}", graph_error(403, "accessDenied"))

        unlinked = await run_full_sync(seeded, db, checkpoints)

        # Libraries chosen under In leave out the site's pages, which are in neither.
        assert unlinked == self.REALLY_GONE | {"records/pg1", "records/pg2"}
        assert OPS_DRIVE in db.kept_record_groups

    async def test_an_unlisted_library_answering_403_is_kept(self, seeded, api, db, checkpoints) -> None:
        api.on("GET", drive_path(OPS_ID), page([]))
        api.on("GET", f"/v1.0/drives/{OPS_DRIVE}", graph_error(403, "accessDenied"))

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert unlinked == self.REALLY_GONE
        assert seeded.full_sync_coverage().complete is True

    @staticmethod
    def fail_during_full_sync(monkeypatch: pytest.MonkeyPatch, connector, db, fails) -> None:
        """Make the full sync's ``get_nodes_by_filters`` raise for the reads ``fails`` picks.

        ``run_full_sync`` installs its own ``get_nodes_by_filters`` just before the run, so the failure is
        wrapped around it from inside ``run_sync``.
        """
        run_sync = connector.run_sync

        async def failing_run_sync() -> None:
            read = db.get_nodes_by_filters

            async def get_nodes_by_filters(collection: str, filters: dict[str, Any], *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
                if fails(collection, filters):
                    raise RuntimeError("database unavailable")
                return await read(collection, filters, *args, **kwargs)

            db.get_nodes_by_filters = get_nodes_by_filters
            await run_sync()

        monkeypatch.setattr(connector, "run_sync", failing_run_sync)

    async def test_a_failed_stored_library_read_makes_the_full_sync_incomplete(
        self, seeded, api, db, checkpoints, monkeypatch
    ) -> None:
        api.on("GET", drive_path(OPS_ID), page([]))
        self.fail_during_full_sync(
            monkeypatch, seeded, db,
            lambda collection, filters: filters.get("groupType") == RecordGroupType.DRIVE.value,
        )

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert seeded.full_sync_coverage().complete is False
        assert unlinked == {f"{RECORDS}/i-old", f"{RECORDS}/pg-old"}, "only Graph's 404s; the sweep does not run"

    async def test_a_library_whose_records_cannot_be_noted_makes_the_full_sync_incomplete(
        self, seeded, api, db, checkpoints, monkeypatch
    ) -> None:
        api.on("GET", drive_path(OPS_ID), page([]))
        read = db.get_records_in_record_group

        async def get_records_in_record_group(connector_id: str, external_group_id: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if external_group_id == OPS_DRIVE:
                raise RuntimeError("database unavailable")
            return await read(connector_id, external_group_id, *args, **kwargs)

        monkeypatch.setattr(db, "get_records_in_record_group", get_records_in_record_group)

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert seeded.full_sync_coverage().complete is False
        assert unlinked == {f"{RECORDS}/i-old", f"{RECORDS}/pg-old"}, "only Graph's 404s; the sweep does not run"

    async def test_an_incremental_run_does_not_read_stored_libraries(self, seeded, api, db, monkeypatch) -> None:
        delta_pages(api, {"d1": page([], delta_link=delta_url("d2"))})
        api.on("GET", drive_path(OPS_ID), page([]))
        node_reads = AsyncMock(return_value=[])
        monkeypatch.setattr(db, "get_nodes_by_filters", node_reads)
        record_reads: list[str] = []
        read = db.get_records_in_record_group

        async def get_records_in_record_group(connector_id: str, external_group_id: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            record_reads.append(external_group_id)
            return await read(connector_id, external_group_id, *args, **kwargs)

        monkeypatch.setattr(db, "get_records_in_record_group", get_records_in_record_group)

        await seeded.run_sync()

        node_reads.assert_not_awaited()
        assert OPS_DRIVE not in record_reads
        tracker = ContainerTracker(seeded.drive_delta_sync_point, f"sharepoint-known-libraries/{OPS_ID}")
        assert OPS_DRIVE in await tracker.known()
        assert self.OPS_LIBRARY <= stored_nodes(db), "still there at the source: nothing of it is deleted"

    async def test_a_file_missing_from_the_listing_that_graph_still_has_keeps_its_links(
        self, seeded, api, db, checkpoints
    ) -> None:
        delta_pages(api, {None: page([root_item(), file_item("i1", "plan.pdf")], delta_link=delta_url("d2"))})

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert "i2" in db.records, "the reconciler keeps it: Graph did not answer 404"
        assert unlinked - self.REALLY_GONE == set()
        assert unlinked & self.REALLY_GONE == self.REALLY_GONE

    async def test_a_file_the_date_filter_excludes_is_still_unlinked_by_a_full_sync(
        self, seeded, api, db, checkpoints
    ) -> None:
        june = int(datetime(2024, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)
        seeded.config_service.config["filters"] = {"sync": {"values": {
            "modified": {"operator": "is_after", "type": "datetime", "value": {"start": june, "end": None}},
        }}}
        recent = {**file_item("i1", "plan.pdf"), "lastModifiedDateTime": "2024-07-01T10:00:00Z"}
        delta_pages(api, {None: page([root_item(), recent, file_item("i2", "budget.pdf")], delta_link=delta_url("d2"))})

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert f"{RECORDS}/i2" in unlinked, "listed but out of scope: neither written nor kept"
        assert seeded.full_sync_coverage().complete is True

    async def test_an_unlisted_file_the_extension_filter_now_excludes_is_not_kept(
        self, seeded, api, db, checkpoints
    ) -> None:
        seeded.config_service.config["filters"] = {"sync": {"values": {
            "file_extensions": {"operator": "in", "value": ["pdf"], "type": "multiselect"},
        }}}
        delta_pages(api, {None: page([root_item(), file_item("i1", "plan.pdf")], delta_link=delta_url("d2"))})
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/i2", file_item("i2", "budget.docx"))

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert unlinked == self.REALLY_GONE | {f"{RECORDS}/i2"}, "still there, but out of scope: not noted kept"
        assert seeded.full_sync_coverage().complete is True

    async def test_an_unlisted_file_the_extension_filter_includes_is_kept(self, seeded, api, db, checkpoints) -> None:
        seeded.config_service.config["filters"] = {"sync": {"values": {
            "file_extensions": {"operator": "in", "value": ["pdf"], "type": "multiselect"},
        }}}
        delta_pages(api, {None: page([root_item(), file_item("i1", "plan.pdf")], delta_link=delta_url("d2"))})

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert unlinked == self.REALLY_GONE

    async def test_an_unlisted_file_whose_read_fails_is_kept_whatever_the_filter(
        self, seeded, api, db, checkpoints
    ) -> None:
        seeded.config_service.config["filters"] = {"sync": {"values": {
            "file_extensions": {"operator": "in", "value": ["pdf"], "type": "multiselect"},
        }}}
        delta_pages(api, {None: page([root_item(), file_item("i1", "plan.pdf")], delta_link=delta_url("d2"))})
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/i2", graph_error(503, "serviceNotAvailable"))

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert unlinked == self.REALLY_GONE, "the re-read failed: whether i2 is in scope is unknown, so it keeps its links"

    async def test_a_page_missing_from_the_listing_that_graph_still_has_keeps_its_links(
        self, seeded, api, db, checkpoints
    ) -> None:
        api.on("GET", PAGES, page([site_page("pg1", "Home")]))

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert "pg2" in db.records, "kept: Graph did not answer 404"
        assert unlinked - self.REALLY_GONE == set()
        assert unlinked & self.REALLY_GONE == self.REALLY_GONE

    async def test_a_page_the_date_filter_excludes_is_still_unlinked(self, seeded, api, db, checkpoints) -> None:
        june = int(datetime(2024, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)
        seeded.config_service.config["filters"] = {"sync": {"values": {
            "modified": {"operator": "is_after", "type": "datetime", "value": {"start": june, "end": None}},
        }}}
        recent = {**site_page("pg1", "Home"), "lastModifiedDateTime": "2024-07-01T10:00:00Z"}
        api.on("GET", PAGES, page([recent, site_page("pg2", "News")]))

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert f"{RECORDS}/pg2" in unlinked, "listed but out of scope: neither written nor kept"
        assert api.calls("GET", f"{PAGES}/pg2") == [], "a listed page is never probed"
        assert seeded.full_sync_coverage().complete is True

    async def test_an_unlisted_page_the_date_filter_now_excludes_is_not_kept(self, seeded, api, db, checkpoints) -> None:
        june = int(datetime(2024, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)
        seeded.config_service.config["filters"] = {"sync": {"values": {
            "modified": {"operator": "is_after", "type": "datetime", "value": {"start": june, "end": None}},
        }}}
        recent = {**site_page("pg1", "Home"), "lastModifiedDateTime": "2024-07-01T10:00:00Z"}
        api.on("GET", PAGES, page([recent]))

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert api.calls("GET", f"{PAGES}/pg2"), "unlisted: probed"
        # The filter also leaves out the seeded files; only the pages are judged here.
        pages_unlinked = {node for node in unlinked if node.startswith(f"{RECORDS}/pg")}
        assert pages_unlinked == {f"{RECORDS}/pg-old", f"{RECORDS}/pg2"}, "still there, but out of scope: not noted kept"

    async def test_an_unlisted_page_the_date_filter_includes_is_kept(self, seeded, api, db, checkpoints) -> None:
        june = int(datetime(2024, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)
        seeded.config_service.config["filters"] = {"sync": {"values": {
            "modified": {"operator": "is_after", "type": "datetime", "value": {"start": june, "end": None}},
        }}}
        recent = {**site_page("pg1", "Home"), "lastModifiedDateTime": "2024-07-01T10:00:00Z"}
        api.on("GET", PAGES, page([recent]))
        api.on("GET", f"{PAGES}/pg2", {**site_page("pg2", "News"), "lastModifiedDateTime": "2024-07-02T10:00:00Z"})

        unlinked = await run_full_sync(seeded, db, checkpoints)

        # The filter also leaves out the seeded files; only the pages are judged here.
        assert {node for node in unlinked if node.startswith(f"{RECORDS}/pg")} == {f"{RECORDS}/pg-old"}

    async def test_an_unlisted_system_page_is_not_kept(self, seeded, api, db, checkpoints) -> None:
        api.on("GET", PAGES, page([site_page("pg1", "Home")]))
        api.on("GET", f"{PAGES}/pg2", {**site_page("pg2", "News"), "createdBy": {"user": {"displayName": "System Account"}}})

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert unlinked == self.REALLY_GONE | {f"{RECORDS}/pg2"}

    async def test_a_system_page_is_still_unlinked(self, seeded, api, db, checkpoints) -> None:
        system = {**site_page("pg2", "News"), "createdBy": {"user": {"displayName": "System Account"}}}
        api.on("GET", PAGES, page([site_page("pg1", "Home"), system]))

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert unlinked == self.REALLY_GONE | {f"{RECORDS}/pg2"}

    async def test_an_unlisted_page_graph_cannot_read_is_kept(self, seeded, api, db, checkpoints) -> None:
        api.on("GET", PAGES, page([site_page("pg1", "Home")]))
        api.on("GET", f"{PAGES}/pg2", graph_error(503, "serviceNotAvailable"))

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert unlinked == self.REALLY_GONE
        assert seeded.full_sync_coverage().complete is True, "a page that is not a 404 is not a failed listing"

    async def test_a_site_without_a_name_is_synced_under_its_web_address(self, connector, api, db) -> None:
        serve_eng_and_ops(api)
        api.on("GET", "/v1.0/sites", page([{**site_payload(OPS_ID, OPS_URL, "ops"), "name": "", "displayName": ""}]))

        await connector.run_sync()

        assert db.record_groups[OPS_ID].name == "ops"
        assert self.OPS_SITE <= stored_nodes(db), "its library, file and site group are synced"
        assert connector.full_sync_coverage().complete is True

    async def test_a_stored_site_that_lost_its_name_keeps_its_links(self, seeded, api, db, checkpoints) -> None:
        nameless = {**site_payload(OPS_ID, OPS_URL, "ops"), "name": "", "displayName": ""}
        api.on("GET", "/v1.0/sites", page([nameless]))

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert unlinked == self.REALLY_GONE
        assert seeded.full_sync_coverage().complete is True

    async def test_a_stored_site_without_a_name_or_address_is_kept_and_reported(
        self, seeded, api, db, checkpoints
    ) -> None:
        nameless = {**site_payload(OPS_ID, "", "ops"), "name": "", "displayName": ""}
        api.on("GET", "/v1.0/sites", page([nameless]))

        unlinked = await run_full_sync(seeded, db, checkpoints)
        await asyncio.gather(*seeded._background_tasks)

        assert OPS_ID in db.kept_record_groups
        coverage = seeded.full_sync_coverage()
        assert (coverage.complete, coverage.read_failed) == (True, True)
        assert seeded._health.error_class == "unavailable", "the source's answer was the problem, not a fault of ours"
        assert unlinked == self.REALLY_GONE, "the site is kept whole, and the rest that is gone goes"
        assert [n["title"] for n in seeded._notification_service.sent] == ["SharePoint sync could not read everything"]

    async def test_a_site_the_site_filter_now_excludes_is_not_kept(self, seeded, api, db, checkpoints) -> None:
        seeded.config_service.config["filters"] = {"sync": {"values": {
            "site_ids": {"operator": "not_in", "value": [OPS_ID], "type": "multiselect"},
        }}}
        api.on("GET", "/v1.0/sites", page([]))
        api.on("GET", f"/v1.0/sites/{OPS_ID}", graph_error(403, "accessDenied"))

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert unlinked == self.REALLY_GONE | self.OPS_SITE
        assert {OPS_ID, OPS_DRIVE} & set(db.kept_record_groups) == set()
        assert f"{OPS_ID}-6" not in db.kept_user_groups

    async def test_a_kept_sites_unlisted_subsite_is_probed_on_its_own(self, connector, api, db, checkpoints) -> None:
        sub_id, sub_url, sub_drive = f"{SP_HOST},{'5' * 32},{'6' * 32}", f"{OPS_URL}/sub", "b!drive-sub"
        sub_rest = "/sites/ops/sub/_api/web"
        serve_eng_and_ops(api)
        api.on("GET", f"/v1.0/sites/{OPS_ID}/sites", page([site_payload(sub_id, sub_url, "sub")]))
        api.on("GET", f"/v1.0/sites/{sub_id}", site_payload(sub_id, sub_url, "sub"))
        api.on("GET", f"/v1.0/sites/{sub_id}/sites", page([]))
        api.on("GET", f"/v1.0/sites/{sub_id}/pages", page([]))
        api.on("GET", f"{sub_rest}/roleassignments", rest_users(role_assignment(sp_group(7, "Sub Members"), "Edit")))
        api.on("GET", f"{sub_rest}/sitegroups", rest_users(sp_group(7, "Sub Members")))
        api.on("GET", f"{sub_rest}/sitegroups/GetById(7)/users", rest_users(sp_user(11, "ana@contoso.com")))
        sub_root = {**root_item(), "id": "root-sub", "parentReference": {"driveId": sub_drive}}
        sub_file = file_item("s1", "sub.pdf", parent_id="root-sub")
        sub_file["parentReference"]["driveId"] = sub_drive
        api.on("GET", drive_path(sub_id), page([drive_payload(sub_drive, "Sub Docs")]))
        api.on("GET", f"/v1.0/drives/{sub_drive}/root", sub_root)
        serve_library_permissions(api, drive_id=sub_drive)
        api.on("GET", delta_path(sub_drive, sub_id), page([sub_root, sub_file], delta_link=delta_url("s1", sub_drive)))
        serve_item(api, "s1", [], drive_id=sub_drive)
        await connector.run_sync()
        sub_site = {f"{RECORD_GROUPS}/{sub_id}", f"{RECORD_GROUPS}/{sub_drive}", f"{RECORDS}/{sub_drive}:root:root-sub",
                    f"{RECORDS}/s1", f"{USER_GROUPS}/{sub_id}-7"}
        assert sub_site | self.OPS_SITE <= stored_nodes(db)
        delete_the_really_gone(api)
        api.on("GET", "/v1.0/sites", page([]))
        api.on("GET", f"/v1.0/sites/{OPS_ID}", graph_error(403, "accessDenied"))
        api.on("GET", f"/v1.0/sites/{sub_id}", graph_error(404, "itemNotFound"))

        unlinked = await run_full_sync(connector, db, checkpoints)

        assert unlinked == self.REALLY_GONE | sub_site
        assert sub_id not in db.record_groups, "Graph's 404 deletes it"

    async def test_a_failed_stored_site_read_makes_the_full_sync_incomplete(
        self, seeded, api, db, checkpoints, monkeypatch
    ) -> None:
        api.on("GET", "/v1.0/sites", page([]))
        api.on("GET", f"/v1.0/sites/{OPS_ID}", graph_error(403, "accessDenied"))
        self.fail_during_full_sync(
            monkeypatch, seeded, db,
            lambda collection, filters: filters.get("groupType") == RecordGroupType.SHAREPOINT_SITE.value,
        )

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert seeded.full_sync_coverage().complete is False
        assert unlinked == {f"{RECORDS}/i-old", f"{RECORDS}/pg-old"}, "only Graph's 404s; the sweep does not run"

    async def test_a_failed_user_group_read_for_a_kept_site_makes_the_full_sync_incomplete(
        self, seeded, api, db, checkpoints, monkeypatch
    ) -> None:
        api.on("GET", "/v1.0/sites", page([]))
        api.on("GET", f"/v1.0/sites/{OPS_ID}", graph_error(403, "accessDenied"))
        self.fail_during_full_sync(monkeypatch, seeded, db, lambda collection, filters: collection == USER_GROUPS)

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert seeded.full_sync_coverage().complete is False
        assert unlinked == {f"{RECORDS}/i-old", f"{RECORDS}/pg-old"}, "only Graph's 404s; the sweep does not run"

    async def test_only_the_kept_sites_user_groups_are_noted(self, seeded, api, db, checkpoints) -> None:
        api.on("GET", "/v1.0/sites", page([]))
        api.on("GET", f"/v1.0/sites/{OPS_ID}", graph_error(403, "accessDenied"))

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert db.kept_user_groups == [f"{OPS_ID}-6"]
        assert f"{USER_GROUPS}/g-old" in unlinked

    async def test_an_incremental_run_does_not_read_stored_sites(self, seeded, api, db, monkeypatch) -> None:
        delta_pages(api, {"d1": page([], delta_link=delta_url("d2"))})
        api.on("GET", "/v1.0/sites", page([]))
        api.on("GET", f"/v1.0/sites/{OPS_ID}", graph_error(403, "accessDenied"))
        node_reads = AsyncMock(return_value=[])
        monkeypatch.setattr(db, "get_nodes_by_filters", node_reads)

        with left_out(seeded, "neither listed nor readable"):
            await seeded.run_sync()

        node_reads.assert_not_awaited()
        assert OPS_ID in await ContainerTracker(seeded.drive_delta_sync_point, "sharepoint-known-sites").known()
        assert self.OPS_SITE <= stored_nodes(db), "still there at the source: nothing of it is deleted"

    async def test_a_site_with_no_name_or_address_not_stored_notes_nothing(
        self, connector, api, db, checkpoints
    ) -> None:
        serve_eng_and_ops(api)
        api.on("GET", "/v1.0/sites", page([{**site_payload(OPS_ID, "", "ops"), "name": "", "displayName": ""}]))

        await run_full_sync(connector, db, checkpoints)

        assert db.kept_record_groups == []
        assert OPS_ID not in db.record_groups
        assert connector.full_sync_coverage().read_failed is True, "the site was left out, and the run says so"

    async def test_a_site_group_whose_members_fail_to_read_keeps_its_members_and_links(
        self, seeded, api, db, checkpoints
    ) -> None:
        api.on("GET", f"{OPS_REST}/sitegroups/GetById(6)/users", graph_error(503, "serviceNotAvailable"))

        unlinked = await run_full_sync(seeded, db, checkpoints)

        assert db.user_groups[f"{OPS_ID}-6"] == ["ana@contoso.com"], "never rewritten emptier"
        coverage = seeded.full_sync_coverage()
        assert (coverage.complete, coverage.read_failed) == (True, True), "the group is noted as kept, and the rest is removed"
        assert unlinked == self.REALLY_GONE


OFF = ProgressStatus.AUTO_INDEX_OFF.value
MANUAL_INDEXING = {"enable_manual_sync": {"operator": "is", "value": True, "type": "boolean"}}


class TestIndexingSwitchesReachUnchangedRecords:
    """A sync applies the indexing switches saved now to records it stored unindexed before.

    The save decides indexing again for a record stored AUTO_INDEX_OFF, but an unchanged item only had its
    permissions replaced, so turning Enable Manual Indexing off left every record synced before unindexed.
    """

    async def test_an_unchanged_file_stored_unindexed_is_saved_once_indexing_is_allowed(self, connector, api, db) -> None:
        seed_file(db, connector, "i1", "plan.pdf", etag="e1", xor="h1").indexing_status = OFF
        delta_pages(api, {None: page([file_item("i1", "plan.pdf", etag="e1", xor="h1")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])
        connector.indexing_filters = FilterCollection()

        await sync_site(connector)

        (saved,), = db.record_batches
        assert saved.external_record_id == "i1" and saved.indexing_status != OFF, "the save decides indexing again"
        assert [r.external_record_id for r, _ in db.permission_updates] == ["i1"], "stored grants are still replaced"
        assert db.content_updates == [] and db.metadata_updates == []

    async def test_an_unchanged_file_parked_while_the_connector_was_off_is_saved_once_indexing_is_allowed(
        self, connector, api, db,
    ) -> None:
        # The requeue on enable leaves a parked record to this full sync when the indexing filters changed while the
        # connector was off, so this save is its only indexing event.
        stored = seed_file(db, connector, "i1", "plan.pdf", etag="e1", xor="h1")
        stored.indexing_status, stored.reason = OFF, CONNECTOR_OFF
        delta_pages(api, {None: page([file_item("i1", "plan.pdf", etag="e1", xor="h1")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])
        connector.indexing_filters = FilterCollection()

        await sync_site(connector)

        (saved,), = db.record_batches
        assert saved.external_record_id == "i1" and saved.indexing_status != OFF, "the save decides indexing again"

    async def test_an_unchanged_file_the_requeue_already_queued_is_not_saved_again(self, connector, api, db) -> None:
        seed_file(db, connector, "i1", "plan.pdf", etag="e1", xor="h1").indexing_status = ProgressStatus.QUEUED.value
        delta_pages(api, {None: page([file_item("i1", "plan.pdf", etag="e1", xor="h1")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])
        connector.indexing_filters = FilterCollection()

        await sync_site(connector)

        assert db.record_batches == [], "its indexing event is already sent"

    async def test_an_unchanged_file_stays_unsaved_while_manual_indexing_is_on(self, connector, api, db) -> None:
        seed_file(db, connector, "i1", "plan.pdf", etag="e1", xor="h1").indexing_status = OFF
        delta_pages(api, {None: page([file_item("i1", "plan.pdf", etag="e1", xor="h1")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])
        connector.indexing_filters = FilterCollection.from_dict(MANUAL_INDEXING)

        await sync_site(connector)

        assert db.record_batches == []
        assert db.records["i1"].indexing_status == OFF

    async def test_an_unchanged_file_already_indexed_is_not_saved_again(self, connector, api, db) -> None:
        seed_file(db, connector, "i1", "plan.pdf", etag="e1", xor="h1").indexing_status = ProgressStatus.COMPLETED.value
        delta_pages(api, {None: page([file_item("i1", "plan.pdf", etag="e1", xor="h1")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])
        connector.indexing_filters = FilterCollection()

        await sync_site(connector)

        assert db.record_batches == [], "only a record left unindexed is saved again"

    async def test_a_documents_switch_turned_off_keeps_an_unchanged_file_unsaved(self, connector, api, db) -> None:
        seed_file(db, connector, "i1", "plan.pdf", etag="e1", xor="h1").indexing_status = OFF
        delta_pages(api, {None: page([file_item("i1", "plan.pdf", etag="e1", xor="h1")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])
        connector.indexing_filters = FilterCollection.from_dict(
            {"documents": {"operator": "is", "value": False, "type": "boolean"}}
        )

        await sync_site(connector)

        assert db.record_batches == []

    async def test_a_renamed_file_stored_unindexed_is_saved_after_its_metadata_update(self, connector, api, db) -> None:
        seed_file(db, connector, "i1", "plan.pdf", etag="e1", xor="h1").indexing_status = OFF
        delta_pages(api, {None: page([file_item("i1", "plan-final.pdf", etag="e2", xor="h1")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])
        connector.indexing_filters = FilterCollection()

        await sync_site(connector)

        assert [r.record_name for r in db.metadata_updates] == ["plan-final.pdf"]
        (saved,), = db.record_batches
        assert saved.record_name == "plan-final.pdf" and saved.indexing_status != OFF

    async def test_an_edited_file_stored_unindexed_is_indexed_by_its_content_update_alone(self, connector, api, db) -> None:
        seed_file(db, connector, "i1", "plan.pdf", etag="e1", xor="h1").indexing_status = OFF
        delta_pages(api, {None: page([file_item("i1", "plan.pdf", etag="e2", xor="h2")], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])
        connector.indexing_filters = FilterCollection()

        await sync_site(connector)

        assert [r.external_record_id for r in db.content_updates] == ["i1"]
        assert db.content_updates[0].indexing_status != OFF
        assert db.record_batches == [], "the content update already asks for indexing"

    async def test_an_unchanged_page_stored_unindexed_is_saved_once_pages_are_indexed(self, connector, api, db) -> None:
        serve_site(api)
        await connector._get_all_sites()
        seed_page(db, connector, "pg1", "Home", etag="pe1").indexing_status = OFF
        api.on("GET", PAGES, page([site_page("pg1", "Home")]))
        delta_pages(api, {None: page([], delta_link=delta_url("d1"))})
        connector.indexing_filters = FilterCollection()

        await sync_site(connector)

        saved = [r for batch in db.record_batches for r in batch if r.external_record_id == "pg1"]
        assert len(saved) == 1 and saved[0].indexing_status != OFF

    async def test_an_unchanged_page_stays_unsaved_while_pages_are_not_indexed(self, connector, api, db) -> None:
        serve_site(api)
        await connector._get_all_sites()
        seed_page(db, connector, "pg1", "Home", etag="pe1").indexing_status = OFF
        api.on("GET", PAGES, page([site_page("pg1", "Home")]))
        delta_pages(api, {None: page([], delta_link=delta_url("d1"))})
        connector.indexing_filters = FilterCollection.from_dict(
            {"pages": {"operator": "is", "value": False, "type": "boolean"}}
        )

        await sync_site(connector)

        assert not [r for batch in db.record_batches for r in batch if r.external_record_id == "pg1"]
