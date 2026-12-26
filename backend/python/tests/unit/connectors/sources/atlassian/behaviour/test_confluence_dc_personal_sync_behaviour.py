"""Confluence Data Center (personal) sync, driven end to end over a fake REST API.

The connector, its Confluence client and its request builder are all real; the
Confluence server is an in-memory stub and our databases are in-memory fakes.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx
import pytest
from atlassian_behaviour_fakes import (
    AtlassianApiStub,
    FakeCheckpointStore,
    FakeConfigService,
    FakeRecordsDb,
    json_response,
    logged,
    record_logs,
    run_full_sync,
)
from confluence_dc_removal_fakes import RemovalRecordsDb, unlinked_by_full_sync
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from app.config.constants.arangodb import ProgressStatus
from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)
from app.connectors.core.sync.run_context import (
    SyncRunStats,
    bind_run_stats,
    unread_parts,
)
from app.connectors.sources.atlassian.confluence_datacenter_personal.connector import (
    ConfluenceDataCenterPersonalConnector,
)
from app.models.entities import (
    CommentRecord,
    FileRecord,
    RecordGroupType,
    RecordType,
    WebpageRecord,
)
from app.sources.client.confluence.confluence import ConfluenceRESTClientViaToken
from app.sources.external.confluence.confluence import ConfluenceDataSource
from app.utils.api_call import ApiCallError
from tests.support.log_capture import logged_line

CONNECTOR_ID = "conf-dc-personal-1"
BASE = "https://confluence.example.com"
API = "/rest/api"
FAKE_PAT = "fake-pat-for-tests"


def space(key: str, sid: int) -> dict[str, Any]:
    return {
        "id": sid,
        "key": key,
        "name": f"{key} space",
        "history": {"createdDate": "2024-01-01T00:00:00.000Z"},
        "_links": {"webui": f"/display/{key}"},
    }


def content(
    cid: str,
    space_key: str = "ENG",
    space_id: int = 10,
    version: int = 1,
    when: str = "2024-05-01T10:00:00.000Z",
    ancestors: Optional[list[dict[str, Any]]] = None,
    attachments: Optional[list[dict[str, Any]]] = None,
    attachment_total: Optional[int] = None,
    ctype: str = "page",
) -> dict[str, Any]:
    atts = attachments or []
    return {
        "id": cid,
        "type": ctype,
        "title": f"Title {cid}",
        "space": {"id": space_id, "key": space_key},
        "history": {
            "createdDate": "2024-01-01T00:00:00.000Z",
            "lastUpdated": {"when": when, "number": version},
        },
        "ancestors": ancestors or [],
        "children": {"attachment": {"results": atts, "size": attachment_total if attachment_total is not None else len(atts)}},
        "_links": {"webui": f"/pages/viewpage.action?pageId={cid}"},
    }


def attachment(aid: str, title: str = "report.pdf", media: str = "application/pdf") -> dict[str, Any]:
    return {
        "id": aid,
        "title": title,
        "version": {"number": 1, "when": "2024-05-01T10:00:00.000Z"},
        "extensions": {"mediaType": media, "fileSize": 2048},
        "_links": {"webui": f"/download/attachments/{aid}"},
    }


def unparsable_backfill(request: httpx.Request) -> httpx.Response:
    """The homepage's last-modified lookup reads fine; the full read that backfills it gets a body that is not JSON."""
    if AtlassianApiStub.query(request).get("expand") == "history.lastUpdated,version,space":
        return json_response(content("500"))
    return httpx.Response(200, content=b"<html>proxy error</html>")


def listing(results: list[dict[str, Any]], next_start: Optional[int] = None) -> dict[str, Any]:
    links: dict[str, Any] = {"base": BASE, "context": ""}
    if next_start is not None:
        links["next"] = f"{API}/content/search?limit=50&start={next_start}"
    return {"results": results, "size": len(results), "_links": links}


class ContentSearch:
    """Answers ``/content/search`` per (type, space, start) and remembers each CQL.

    ``/content``, a space's database listing, holds by default every item the
    search pages have ever returned for that space; ``existing`` replaces that
    per (type, space).
    """

    def __init__(self) -> None:
        self.pages: dict[tuple[str, str, int], object] = {}
        self.cql: list[str] = []
        self.ever_listed: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
        self.existing: dict[tuple[str, str], list[dict[str, Any]] | httpx.Response] = {}
        self.archived: dict[str, list[dict[str, Any]]] = {}

    def add(self, ctype: str, space_key: str, start: int, response: object) -> None:
        self.pages[(ctype, space_key, start)] = response
        if isinstance(response, dict):
            for item in response.get("results", []):
                self.ever_listed.setdefault((ctype, space_key), {})[str(item["id"])] = item

    def database(self, request: httpx.Request) -> httpx.Response:
        q = AtlassianApiStub.query(request)
        key = (q["type"], q["spaceKey"])
        if q.get("status") == "archived":
            items: list[dict[str, Any]] | httpx.Response = self.archived.get(q["spaceKey"], []) if q["type"] == "page" else []
        else:
            items = self.existing.get(key, list(self.ever_listed.get(key, {}).values()))
        if isinstance(items, httpx.Response):
            return httpx.Response(items.status_code, headers=items.headers, content=items.content)
        start, limit = int(q.get("start", 0)), int(q.get("limit", 25))
        more = start + limit < len(items)
        return json_response(listing(items[start:start + limit], next_start=start + limit if more else None))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        q = AtlassianApiStub.query(request)
        cql = q["cql"]
        self.cql.append(cql)
        ctype = "page" if cql.startswith("type=page") else "blogpost"
        space_key = cql.split("space='")[1].split("'")[0]
        response = self.pages.get((ctype, space_key, int(q.get("start", 0))), listing([]))
        return response if isinstance(response, httpx.Response) else json_response(response)


def stub_spaces(api: AtlassianApiStub, *pages_of_spaces: dict[str, Any]) -> None:
    api.on("GET", f"{API}/space", list(pages_of_spaces))


def space_page(spaces: list[dict[str, Any]], next_start: Optional[int] = None) -> dict[str, Any]:
    links: dict[str, Any] = {"base": BASE}
    if next_start is not None:
        links["next"] = f"{API}/space?limit=25&start={next_start}"
    return {"results": spaces, "_links": links}


async def make_connector(
    api: AtlassianApiStub,
    db: FakeRecordsDb,
    checkpoints: FakeCheckpointStore,
    filters: Optional[dict[str, Any]] = None,
) -> ConfluenceDataCenterPersonalConnector:
    config = {
        "auth": {"authType": "API_TOKEN", "baseUrl": f"{BASE}/", "apiToken": FAKE_PAT},
        "filters": filters or {},
    }
    connector = ConfluenceDataCenterPersonalConnector(
        logging.getLogger("test.confluence_dc_personal"),
        db,
        checkpoints,
        FakeConfigService(CONNECTOR_ID, config),
        CONNECTOR_ID,
        "personal",
        "creator-user-1",
    )
    assert await connector.init() is True
    api.on_suffix("GET", "/child/comment", {"results": [], "_links": {"base": BASE}})
    api.on_suffix("GET", "/child/attachment", {"results": [], "_links": {"base": BASE}})
    api.install(connector.external_client.get_client())
    return connector


@pytest.fixture
def search(atlassian_api: AtlassianApiStub) -> ContentSearch:
    handler = ContentSearch()
    atlassian_api.on("GET", f"{API}/content/search", handler)
    atlassian_api.on("GET", f"{API}/content", handler.database)
    return handler


@pytest.fixture
def records_db() -> RemovalRecordsDb:
    return RemovalRecordsDb()


def saved(db: FakeRecordsDb, record_type: RecordType) -> dict[str, Any]:
    return {k: r for k, r in db.records.items() if r.record_type == record_type}


class TestTheStubIsTheRealClientStack:
    async def test_connector_talks_through_real_client_and_request_builder(
        self, atlassian_api, records_db, checkpoints
    ) -> None:
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        assert type(connector.data_source) is ConfluenceDataSource
        assert type(connector.external_client.get_client()) is ConfluenceRESTClientViaToken
        assert isinstance(connector.external_client.get_client().client, httpx.AsyncClient)

        atlassian_api.on("GET", f"{API}/space", space_page([space("ENG", 10)]))
        assert await connector.test_connection_and_access() is True

        request = atlassian_api.requests[-1]
        assert str(request.url).startswith(f"{BASE}{API}/space?")
        assert request.headers["Authorization"] == f"Bearer {FAKE_PAT}"

    async def test_connection_check_reports_a_rejected_token(self, atlassian_api, records_db, checkpoints) -> None:
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        atlassian_api.on("GET", f"{API}/space", json_response({"message": "Unauthorized"}, status=401))
        assert await connector.test_connection_and_access() is False

    async def test_init_fails_cleanly_without_a_token(self, records_db, checkpoints) -> None:
        config = {"auth": {"authType": "API_TOKEN", "baseUrl": BASE, "apiToken": ""}}
        connector = ConfluenceDataCenterPersonalConnector(
            logging.getLogger("t"), records_db, checkpoints, FakeConfigService(CONNECTOR_ID, config),
            CONNECTOR_ID, "personal", "creator-user-1",
        )
        assert await connector.init() is False
        with pytest.raises(HTTPException):
            await connector._get_fresh_datasource()


class TestFirstFullSync:
    async def test_every_page_of_spaces_and_content_is_synced_and_checkpointed(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        stub_spaces(
            atlassian_api,
            space_page([space("ENG", 10), space("OPS", 20)], next_start=2),
            space_page([space("HR", 30)]),
        )
        search.add("page", "ENG", 0, listing([content("p1"), content("p2")], next_start=2))
        search.add("page", "ENG", 2, listing([content("p3")]))
        search.add("blogpost", "OPS", 0, listing([content("b1", "OPS", 20, ctype="blogpost")]))
        connector = await make_connector(atlassian_api, records_db, checkpoints)

        await connector.run_sync()

        space_requests = atlassian_api.calls("GET", f"{API}/space")
        listing_starts = [AtlassianApiStub.query(r).get("start") for r in space_requests if "homepage" not in r.url.query.decode()]
        assert listing_starts == ["0", "2"]
        assert set(records_db.record_groups) == {"10", "20", "30"}

        assert set(saved(records_db, RecordType.CONFLUENCE_PAGE)) == {"p1", "p2", "p3"}
        assert set(saved(records_db, RecordType.CONFLUENCE_BLOGPOST)) == {"b1"}
        first_cql = next(c for c in search.cql if "space='ENG'" in c and c.startswith("type=page"))
        assert "lastModified >" not in first_cql
        assert first_cql.endswith("order by lastModified asc")

        pages_checkpoint = checkpoints.values_for("confluence_pages/ENG")
        assert pages_checkpoint and pages_checkpoint["last_sync_time"].endswith("Z")
        assert checkpoints.values_for("confluence_blogposts/OPS")
        assert checkpoints.values_for("confluence_pages/HR") is None, "nothing synced, so no checkpoint"
        assert atlassian_api.unrouted == []

    async def test_only_the_creator_is_linked_to_the_app_and_nothing_carries_a_grant(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1")]))
        connector = await make_connector(atlassian_api, records_db, checkpoints)

        await connector.run_sync()

        assert {u.email for u in records_db.app_users} == {"owner@example.com"}
        assert records_db.user_groups == [], "no ConnectorGroup is written"
        assert records_db.record_group_permissions["10"] == [], "the space inherits from the app"
        assert records_db.record_groups["10"].inherit_permissions is True
        assert records_db.record_permissions["p1"] == [], "pages inherit from the space rather than carrying their own"

    async def test_without_a_known_creator_nobody_is_granted_access(self, atlassian_api, checkpoints, search) -> None:
        db = FakeRecordsDb(creator_email=None)
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        connector = await make_connector(atlassian_api, db, checkpoints)

        await connector.run_sync()

        assert db.app_users == []
        assert db.user_groups == []
        assert db.record_group_permissions["10"] == []

    async def test_next_link_without_offset_continues_while_pages_are_full(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        next_without_offset = f"{API}/content/search?limit=50"
        full_page = {"results": [content(f"p{i}") for i in range(50)], "_links": {"base": BASE, "next": next_without_offset}}
        search.add("page", "ENG", 0, full_page)
        search.add("page", "ENG", 50, listing([content("p50")]))
        connector = await make_connector(atlassian_api, records_db, checkpoints)

        await connector.run_sync()

        assert len(saved(records_db, RecordType.CONFLUENCE_PAGE)) == 51


class TestIncrementalSync:
    async def test_second_run_asks_only_for_recent_changes_and_updates_records_in_place(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1", version=1), content("p2", version=1)]))
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        await connector.run_sync()
        first = {k: (r.id, r.version) for k, r in records_db.records.items()}
        checkpoint = checkpoints.values_for("confluence_pages/ENG")["last_sync_time"]

        moved = content("p1", version=2, ancestors=[{"id": "p2", "type": "page"}])
        search.add("page", "ENG", 0, listing([moved]))
        search.cql.clear()
        await connector.run_sync()

        cql = next(c for c in search.cql if c.startswith("type=page"))
        since = datetime.strptime(checkpoint, "%Y-%m-%dT%H:%M:%S.000Z").replace(tzinfo=timezone.utc) - timedelta(hours=24)
        assert f'lastModified > "{since.strftime("%Y-%m-%d %H:%M")}"' in cql

        assert len(saved(records_db, RecordType.CONFLUENCE_PAGE)) == 2, "no duplicates"
        p1 = records_db.records["p1"]
        assert p1.id == first["p1"][0], "same record, updated in place"
        assert p1.version == first["p1"][1] + 1
        assert p1.external_revision_id == "2"
        assert p1.parent_external_record_id == "p2"
        assert p1.parent_record_type == RecordType.CONFLUENCE_PAGE

    async def test_an_unchanged_page_seen_again_keeps_its_version(self, atlassian_api, records_db, checkpoints, search) -> None:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1", version=3)]))
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        await connector.run_sync()
        before = (records_db.records["p1"].id, records_db.records["p1"].version)

        await connector.run_sync()

        assert (records_db.records["p1"].id, records_db.records["p1"].version) == before

    async def test_saved_date_filter_and_checkpoint_combine_to_the_later_one(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        filters = {"sync": {"values": {"modified": {"operator": "is_after", "type": "datetime", "value": {"start": 1577836800000}}}}}
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1")]))
        connector = await make_connector(atlassian_api, records_db, checkpoints, filters=filters)
        await connector.run_sync()
        assert any('lastModified > "2020-01-01 00:00"' in c for c in search.cql), "the filter date as set"

        search.cql.clear()
        await connector.run_sync()

        page_cql = next(c for c in search.cql if c.startswith("type=page"))
        assert '"2020-01-01' not in page_cql, "the newer checkpoint wins over the older filter date"

    async def test_a_filter_date_inside_the_checkpoint_look_back_bounds_the_search(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1")]))
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        await connector.run_sync()
        checkpoint = checkpoints.values_for("confluence_pages/ENG")["last_sync_time"]
        checkpoint_at = datetime.strptime(checkpoint, "%Y-%m-%dT%H:%M:%S.000Z").replace(tzinfo=timezone.utc)

        inside_look_back = checkpoint_at - timedelta(hours=12)
        connector.config_service.config["filters"] = {"sync": {"values": {
            "modified": {"operator": "is_after", "type": "datetime", "value": {"start": int(inside_look_back.timestamp() * 1000)}},
        }}}
        search.cql.clear()
        await connector.run_sync()

        cql = next(c for c in search.cql if c.startswith("type=page"))
        assert f'lastModified > "{inside_look_back.strftime("%Y-%m-%d %H:%M")}"' in cql, "nothing from before the filter date"
        assert cql.count("lastModified >") == 1


class TestFilters:
    async def test_date_filters_reach_the_search_as_set(self, atlassian_api, records_db, checkpoints, search) -> None:
        def ms(*parts: int) -> int:
            return int(datetime(*parts, tzinfo=timezone.utc).timestamp() * 1000)

        filters = {"sync": {"values": {
            "modified": {"operator": "is_between", "type": "datetime", "value": {"start": ms(2024, 3, 1, 9, 30), "end": ms(2024, 6, 1, 18)}},
            "created": {"operator": "is_between", "type": "datetime", "value": {"start": ms(2023, 1, 1), "end": ms(2024, 2, 1, 12)}},
        }}}
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1")]))
        connector = await make_connector(atlassian_api, records_db, checkpoints, filters=filters)

        await connector.run_sync()

        for ctype in ("page", "blogpost"):
            cql = next(c for c in search.cql if c.startswith(f"type={ctype}"))
            assert 'lastModified > "2024-03-01 09:30"' in cql
            assert 'lastModified < "2024-06-01 18:00"' in cql, "not a day early"
            assert 'created > "2023-01-01 00:00"' in cql
            assert 'created < "2024-02-01 12:00"' in cql, "not a day early"

    async def test_included_spaces_are_requested_by_key(self, atlassian_api, records_db, checkpoints, search) -> None:
        filters = {"sync": {"values": {"space_keys": {"operator": "in", "type": "list", "value": ["ENG", "OPS"]}}}}
        stub_spaces(atlassian_api, space_page([space("ENG", 10), space("OPS", 20)]))
        connector = await make_connector(atlassian_api, records_db, checkpoints, filters=filters)

        await connector.run_sync()

        first = atlassian_api.calls("GET", f"{API}/space")[0]
        assert first.url.params.get_list("spaceKey") == ["ENG", "OPS"]

    async def test_excluded_spaces_are_neither_saved_nor_crawled(self, atlassian_api, records_db, checkpoints, search) -> None:
        filters = {"sync": {"values": {"space_keys": {"operator": "not_in", "type": "list", "value": ["HR"]}}}}
        stub_spaces(atlassian_api, space_page([space("ENG", 10), space("HR", 30)]))
        search.add("page", "HR", 0, listing([content("secret", "HR", 30)]))
        connector = await make_connector(atlassian_api, records_db, checkpoints, filters=filters)

        await connector.run_sync()

        assert set(records_db.record_groups) == {"10"}
        assert not any("space='HR'" in c for c in search.cql)
        assert "secret" not in records_db.records

    async def test_page_filter_is_sent_with_children_and_indexing_off_is_respected(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        filters = {
            "sync": {"values": {"page_ids": {"operator": "not_in", "type": "list", "value": ["99"]}}},
            "indexing": {"values": {"pages": {"operator": "is", "type": "boolean", "value": False}}},
        }
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1")]))
        connector = await make_connector(atlassian_api, records_db, checkpoints, filters=filters)

        await connector.run_sync()

        page_cql = next(c for c in search.cql if c.startswith("type=page"))
        assert "NOT (id in (99) OR ancestor in (99))" in page_cql
        assert records_db.records["p1"].indexing_status == ProgressStatus.AUTO_INDEX_OFF.value


class TestAttachmentsAndComments:
    async def test_truncated_inline_attachment_list_is_fetched_in_full(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1", attachments=[attachment("att1")], attachment_total=3)]))
        atlassian_api.on(
            "GET",
            f"{API}/content/p1/child/attachment",
            {"results": [attachment("att1"), attachment("att2", "diagram.png", "image/png"), attachment("att3", "notes.txt", "text/plain")], "_links": {"base": BASE}},
        )
        filters = {"indexing": {"values": {"page_attachments": {"operator": "is", "type": "boolean", "value": False}}}}
        connector = await make_connector(atlassian_api, records_db, checkpoints, filters=filters)

        await connector.run_sync()

        files = saved(records_db, RecordType.FILE)
        assert set(files) == {"att1", "att2", "att3"}
        page = records_db.records["p1"]
        for f in files.values():
            assert f.parent_external_record_id == "p1"
            assert f.parent_node_id == page.id
            assert f.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value
        assert files["att2"].extension == "png"
        assert files["att1"].size_in_bytes == 2048
        assert files["att1"].weburl == f"{BASE}/download/attachments/att1"

    @pytest.mark.parametrize("inline", [
        pytest.param({"size": 2}, id="no-results"),
        pytest.param({"results": None, "size": 2}, id="null-results"),
        pytest.param({"results": [], "size": 2}, id="empty-but-says-two"),
    ])
    async def test_an_inline_attachment_list_it_cannot_use_is_fetched_on_its_own(
        self, atlassian_api, records_db, checkpoints, search, inline
    ) -> None:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        page = content("p1")
        page["children"]["attachment"] = inline
        search.add("page", "ENG", 0, listing([page]))
        atlassian_api.on("GET", f"{API}/content/p1/child/attachment",
                         {"results": [attachment("att1"), attachment("att2", "notes.txt", "text/plain")], "_links": {"base": BASE}})
        connector = await make_connector(atlassian_api, records_db, checkpoints)

        await connector.run_sync()

        assert set(saved(records_db, RecordType.FILE)) == {"att1", "att2"}

    @pytest.mark.parametrize("path", ["content/p1/child/comment", "content/p1/child/attachment"])
    async def test_a_child_list_that_failed_holds_the_checkpoint_and_is_read_next_sync(
        self, atlassian_api, records_db, checkpoints, search, path
    ) -> None:
        earlier = "2024-04-01T00:00:00.000Z"
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1", attachments=[attachment("att1")], attachment_total=2)]))
        whole = {"content/p1/child/comment": [footer_comment("c1"), footer_comment("c2")],
                 "content/p1/child/attachment": [attachment("att1"), attachment("att2", "notes.txt", "text/plain")]}
        atlassian_api.on_suffix("GET", "/child/comment", {"results": [], "_links": {"base": BASE}})
        for other, rows in whole.items():
            atlassian_api.on("GET", f"{API}/{other}", {"results": rows, "_links": {"base": BASE}})
        pages = {"0": json_response({"results": whole[path][:1], "_links": {"base": BASE, "next": f"{API}/{path}?start=1"}}),
                 "1": json_response({"message": "busy"}, status=503)}
        atlassian_api.on("GET", f"{API}/{path}", lambda r: pages[AtlassianApiStub.query(r).get("start", "0")])
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        key = generate_record_sync_point_key(RecordType.WEBPAGE.value, "confluence_pages", "ENG")
        await connector.pages_sync_point.update_sync_point(key, {"last_sync_time": earlier})

        await connector.run_sync()

        assert checkpoints.values_for("confluence_pages/ENG")["last_sync_time"] == earlier

        atlassian_api.on("GET", f"{API}/{path}", {"results": whole[path], "_links": {"base": BASE}})
        await connector.run_sync()

        assert {r["id"] for r in whole[path]} <= set(records_db.records), "read again without another edit"

    async def test_a_space_listing_that_repeats_its_page_is_incomplete(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        page = {"results": [space("ENG", 10)], "_links": {"base": BASE, "next": f"{API}/space?start=1"}}
        end = {"results": [], "_links": {"base": BASE}}

        def answer(request: httpx.Request) -> httpx.Response:
            q = AtlassianApiStub.query(request)
            if q.get("expand") == "homepage":
                return json_response({"results": []})
            return json_response(page if int(q.get("start", "0")) < 4 else end)

        atlassian_api.on("GET", f"{API}/space", answer)
        connector = await make_connector(atlassian_api, records_db, checkpoints)

        await connector.run_sync()

        assert connector.full_sync_coverage().complete is False, "a repeated page is not the rest of the list"

    @pytest.mark.parametrize("broken", ["c2", "r1"])
    async def test_a_comment_or_reply_it_cannot_process_makes_the_page_sync_again(
        self, atlassian_api, records_db, checkpoints, search, broken
    ) -> None:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1")]))
        atlassian_api.on_suffix("GET", "/child/comment", {"results": [], "_links": {"base": BASE}})
        atlassian_api.on("GET", f"{API}/content/p1/child/comment",
                         {"results": [footer_comment("c1"), footer_comment("c2")], "_links": {"base": BASE}})
        atlassian_api.on("GET", f"{API}/content/c1/child/comment", {"results": [footer_comment("r1")], "_links": {"base": BASE}})
        records_db.fail_lookup_for = {broken}
        connector = await make_connector(atlassian_api, records_db, checkpoints)

        await connector.run_sync()

        assert connector.full_sync_coverage().complete is False, "the rest is not the whole list"
        records_db.fail_lookup_for = set()
        await connector.run_sync()
        assert {"c1", "c2", "r1"} <= set(records_db.records), "the page is synced again by id, comments and all"

    @pytest.mark.parametrize("path", ["content/p1/child/comment", "content/c1/child/comment", "content/p1/child/attachment"])
    async def test_a_child_list_that_fails_part_way_leaves_the_full_sync_incomplete(
        self, atlassian_api, records_db, checkpoints, search, path
    ) -> None:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1", attachments=[attachment("att1")], attachment_total=2)]))
        first = {"content/p1/child/comment": footer_comment("c1"), "content/c1/child/comment": footer_comment("r1"),
                 "content/p1/child/attachment": attachment("att1")}[path]
        for other in ("content/p1/child/comment", "content/c1/child/comment", "content/p1/child/attachment"):
            atlassian_api.on("GET", f"{API}/{other}", {"results": [], "_links": {"base": BASE}})
        atlassian_api.on("GET", f"{API}/content/p1/child/comment", {"results": [footer_comment("c1")], "_links": {"base": BASE}})
        pages = {"0": json_response({"results": [first], "_links": {"base": BASE, "next": f"{API}/{path}?start=1"}}),
                 "1": json_response({"message": "busy"}, status=503)}
        atlassian_api.on("GET", f"{API}/{path}", lambda r: pages[AtlassianApiStub.query(r).get("start", "0")])
        connector = await make_connector(atlassian_api, records_db, checkpoints)

        await connector.run_sync()

        assert connector.full_sync_coverage().complete is False, "a child list read in part is not the whole of it"

    async def test_footer_and_inline_comments_with_nested_replies_are_synced(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1")]))

        def comment(cid: str, location: str = "footer", resolved: Optional[bool] = None) -> dict[str, Any]:
            ext: dict[str, Any] = {"location": location}
            if location == "inline":
                ext["inlineProperties"] = {"originalSelection": "highlighted words"}
                ext["resolution"] = {"resolved": bool(resolved)}
            return {
                "id": cid,
                "title": f"Re: {cid}",
                "version": {"number": 1, "when": "2024-05-02T10:00:00.000Z", "by": {"userKey": "u-42"}},
                "extensions": ext,
                "_links": {"webui": f"/comment/{cid}"},
            }

        atlassian_api.on("GET", f"{API}/content/p1/child/comment", {"results": [comment("c1"), comment("c2", "inline", resolved=True)], "_links": {"base": BASE}})
        atlassian_api.on("GET", f"{API}/content/c1/child/comment", {"results": [comment("c1-reply")], "_links": {"base": BASE}})
        connector = await make_connector(atlassian_api, records_db, checkpoints)

        await connector.run_sync()

        page = records_db.records["p1"]
        footer, reply, inline = records_db.records["c1"], records_db.records["c1-reply"], records_db.records["c2"]
        assert footer.record_type == reply.record_type == RecordType.COMMENT
        assert inline.record_type == RecordType.INLINE_COMMENT
        assert footer.parent_external_record_id == "p1"
        assert reply.parent_external_record_id == "c1"
        assert reply.parent_record_type == RecordType.COMMENT
        assert all(c.parent_node_id == page.id for c in (footer, reply, inline))
        assert inline.resolution_status == "resolved"
        assert inline.comment_selection == "highlighted words"
        assert footer.author_source_id == "u-42"

    async def test_comment_list_is_read_to_the_end(self, atlassian_api, records_db, checkpoints, search) -> None:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1")]))
        by = {"number": 1, "when": "2024-05-02T10:00:00.000Z", "by": {"userKey": "u-1"}}
        first = {"results": [{"id": "c1", "title": "a", "version": by}], "_links": {"base": BASE, "next": f"{API}/content/p1/child/comment?start=1"}}
        second = {"results": [{"id": "c2", "title": "b", "version": by}], "_links": {"base": BASE}}
        seen: list[str] = []

        def comments(request: httpx.Request) -> httpx.Response:
            start = AtlassianApiStub.query(request).get("start", "0")
            seen.append(start)
            return json_response(second if start == "1" else first)

        atlassian_api.on("GET", f"{API}/content/p1/child/comment", comments)
        connector = await make_connector(atlassian_api, records_db, checkpoints)

        await connector.run_sync()

        assert {"c1", "c2"} <= set(records_db.records)
        assert "1" in seen


class TestPartialFailures:
    async def test_one_bad_page_does_not_stop_the_rest(self, atlassian_api, records_db, checkpoints, search) -> None:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1"), content("p2"), content("p3")]))
        records_db.fail_lookup_for = {"p2"}
        connector = await make_connector(atlassian_api, records_db, checkpoints)

        await connector.run_sync()

        assert set(saved(records_db, RecordType.CONFLUENCE_PAGE)) == {"p1", "p3"}

    @pytest.mark.parametrize("answer", [
        pytest.param(json_response({"results": None}), id="null-results"),
        pytest.param(json_response([content("p2")]), id="a-list-body"),
        pytest.param(json_response({"results": [{"title": "no id"}], "size": 1}), id="an-item-without-an-id"),
    ])
    async def test_a_content_page_that_is_not_a_page_leaves_the_full_sync_incomplete(
        self, atlassian_api, records_db, checkpoints, search, answer
    ) -> None:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1")], next_start=1))
        search.add("page", "ENG", 1, answer)
        connector = await make_connector(atlassian_api, records_db, checkpoints)

        await connector.run_sync()

        assert "p1" in records_db.records
        assert connector.full_sync_coverage().complete is False, "the pages it never read must not be unlinked"

    async def test_a_failing_space_listing_page_keeps_what_was_already_synced(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1")], next_start=1))
        search.add("page", "ENG", 1, json_response({"message": "boom"}, status=500))
        connector = await make_connector(atlassian_api, records_db, checkpoints)

        await connector.run_sync()

        assert "p1" in records_db.records

    async def test_only_a_run_that_left_something_unread_ends_in_part(
        self, atlassian_api, records_db, checkpoints, search, caplog
    ) -> None:
        """Each incremental run reads from a checkpoint, which alone must not make it partial."""
        caplog.set_level(logging.INFO)
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1")]))
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        for _ in range(2):
            bind_run_stats(SyncRunStats())
            await connector.run_sync()
            assert unread_parts() == 0
        assert len([m for m in caplog.messages if m.endswith("sync completed successfully")]) == 2
        caplog.clear()

        search.add("page", "ENG", 0, json_response({"message": "boom"}, status=500))
        bind_run_stats(SyncRunStats())
        await connector.run_sync()

        assert unread_parts() == 1
        logged_line(caplog.records, logging.INFO, "sync finished in part: parts not read 1")
        assert not [m for m in caplog.messages if m.endswith("sync completed successfully")]

    async def test_a_failed_listing_page_does_not_move_the_checkpoint_past_unfetched_pages(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1")], next_start=1))
        search.add("page", "ENG", 1, json_response({"message": "rate limited"}, status=429))
        connector = await make_connector(atlassian_api, records_db, checkpoints)

        await connector.run_sync()

        saved_time = checkpoints.values_for("confluence_pages/ENG")
        assert saved_time is None or saved_time["last_sync_time"] <= "2024-05-01T10:00:00.000Z"

    async def test_a_page_that_failed_is_listed_again_next_time(self, atlassian_api, records_db, checkpoints, search) -> None:
        old = "2024-05-01T10:00:00.000Z"
        earlier = "2024-04-01T00:00:00.000Z"
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1", when=old), content("p2", when=old)]))
        records_db.fail_lookup_for = {"p2"}
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        await connector.pages_sync_point.update_sync_point(
            generate_record_sync_point_key(RecordType.WEBPAGE.value, "confluence_pages", "ENG"), {"last_sync_time": earlier}
        )

        await connector.run_sync()

        assert checkpoints.values_for("confluence_pages/ENG")["last_sync_time"] == earlier

        records_db.fail_lookup_for = set()
        await connector.run_sync()

        assert "p2" in saved(records_db, RecordType.CONFLUENCE_PAGE)
        assert checkpoints.values_for("confluence_pages/ENG")["last_sync_time"] > old

    async def test_a_page_that_keeps_failing_is_given_up_on_after_five_syncs(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        recent = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1"), content("p2", when=recent)]))
        records_db.fail_lookup_for = {"p2"}
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        logs = record_logs(connector)

        for attempt in range(1, 5):
            await connector.run_sync()
            stored = checkpoints.values_for("confluence_pages/ENG")
            assert "last_sync_time" not in stored
            assert json.loads(stored["failedPages"]) == {"p2": attempt}

        await connector.run_sync()

        given_up_at = checkpoints.values_for("confluence_pages/ENG")["last_sync_time"]
        assert given_up_at > recent
        assert any("p2" in m and "after 5 syncs" in m for m in logged(logs))

        errors_before = len(logged(logs))
        await connector.run_sync()

        stored = checkpoints.values_for("confluence_pages/ENG")
        assert not any("p2" in m for m in logged(logs)[errors_before:]), "an unchanged given-up page is not tried again"
        assert stored["last_sync_time"] >= given_up_at and json.loads(stored["failedPages"]) == {}
        assert json.loads(stored["givenUpPages"]) == {"p2": recent}

        search.add("page", "ENG", 0, listing([content("p2", version=2, when=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"))]))
        records_db.fail_lookup_for = set()
        await connector.run_sync()

        assert "p2" in saved(records_db, RecordType.CONFLUENCE_PAGE), "once it changes it is tried afresh"
        assert json.loads(checkpoints.values_for("confluence_pages/ENG")["givenUpPages"]) == {}

    async def test_a_given_up_page_is_matched_only_on_a_known_revision(self, atlassian_api, records_db, checkpoints, search) -> None:
        undated = {**content("p2"), "history": {"createdDate": "2024-01-01T00:00:00.000Z"}}
        versioned = {**content("p3"), "history": {"createdDate": "2024-01-01T00:00:00.000Z"}, "version": {"number": 3}}
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([undated, versioned]))
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        key = generate_record_sync_point_key(RecordType.WEBPAGE.value, "confluence_pages", "ENG")
        await connector.pages_sync_point.update_sync_point(
            key, {"last_sync_time": "2024-04-01T00:00:00.000Z", "givenUpPages": json.dumps({"p2": "", "p3": "version:3"})}
        )

        await connector.run_sync()

        pages = saved(records_db, RecordType.CONFLUENCE_PAGE)
        assert "p2" in pages, "with no known time or version it is not skipped"
        assert "p3" not in pages, "an unchanged version number still matches"
        assert json.loads(checkpoints.values_for("confluence_pages/ENG")["givenUpPages"]) == {"p3": "version:3"}

    async def test_a_page_with_no_known_revision_is_not_remembered_when_given_up(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        undated = {**content("p2"), "history": {"createdDate": "2024-01-01T00:00:00.000Z"}}
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1"), undated, content("p3")]))
        records_db.fail_lookup_for = {"p2", "p3"}
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        await connector.pages_sync_point.update_sync_point(
            generate_record_sync_point_key(RecordType.WEBPAGE.value, "confluence_pages", "ENG"),
            {"failedPages": json.dumps({"p2": 4})},
        )

        await connector.run_sync()

        stored = checkpoints.values_for("confluence_pages/ENG")
        assert json.loads(stored["failedPages"]) == {"p3": 1}, "p2 is given up on, p3 still holds the checkpoint"
        assert "p2" not in json.loads(stored.get("givenUpPages") or "{}"), "nothing to match it on, so it isn't kept"

    async def test_an_undated_page_given_up_alone_is_named_and_the_sync_moves_on(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        undated = {**content("p2"), "history": {"createdDate": "2024-01-01T00:00:00.000Z"}}
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1"), undated]))
        records_db.fail_lookup_for = {"p2"}
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        await connector.pages_sync_point.update_sync_point(
            generate_record_sync_point_key(RecordType.WEBPAGE.value, "confluence_pages", "ENG"),
            {"failedPages": json.dumps({"p2": 4})},
        )
        logs = record_logs(connector)

        await connector.run_sync()

        stored = checkpoints.values_for("confluence_pages/ENG")
        assert "last_sync_time" in stored, "bounded like every other page: after 5 syncs the space moves on"
        assert json.loads(stored["failedPages"]) == {}
        assert "p2" not in json.loads(stored.get("givenUpPages") or "{}")
        assert any("p2" in m and "after 5 syncs" in m for m in logged(logs))

    async def test_each_failing_page_has_its_own_count(self, atlassian_api, records_db, checkpoints, search) -> None:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1"), content("p2"), content("p3")]))
        records_db.fail_lookup_for = {"p2"}
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        for _ in range(4):
            await connector.run_sync()

        records_db.fail_lookup_for = {"p2", "p3"}
        await connector.run_sync()

        stored = checkpoints.values_for("confluence_pages/ENG")
        assert json.loads(stored["failedPages"]) == {"p3": 1}, "p3 failed once, so it is not given up with p2"
        assert "last_sync_time" not in stored, "the checkpoint stays held for p3"


class TestSpaceHomepage:
    async def test_homepage_missing_from_search_is_backfilled_once(self, atlassian_api, records_db, checkpoints, search) -> None:
        def spaces(request: httpx.Request) -> httpx.Response:
            if AtlassianApiStub.query(request).get("expand") == "homepage":
                return json_response({"results": [{**space("ENG", 10), "homepage": {"id": 500, "title": "Home"}}]})
            return json_response(space_page([space("ENG", 10)]))

        atlassian_api.on("GET", f"{API}/space", spaces)
        atlassian_api.on("GET", f"{API}/content/500", content("500"))
        search.add("page", "ENG", 0, listing([content("p1")]))
        search.existing[("page", "ENG")] = [content("p1"), content("500")]
        connector = await make_connector(atlassian_api, records_db, checkpoints)

        await connector.run_sync()

        assert {"500", "p1"} <= set(saved(records_db, RecordType.CONFLUENCE_PAGE))
        homepage_saves = [b for b in records_db.record_batches if any(r.external_record_id == "500" for r in b)]
        assert len(homepage_saves) == 1

    async def test_a_given_up_homepage_that_is_still_listed_is_not_fetched_or_saved(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        recent = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")

        def spaces(request: httpx.Request) -> httpx.Response:
            if AtlassianApiStub.query(request).get("expand") == "homepage":
                return json_response({"results": [{**space("ENG", 10), "homepage": {"id": 500, "title": "Home"}}]})
            return json_response(space_page([space("ENG", 10)]))

        atlassian_api.on("GET", f"{API}/space", spaces)
        atlassian_api.on("GET", f"{API}/content/500", content("500", when=recent))
        search.add("page", "ENG", 0, listing([content("500", when=recent), content("p1")]))
        records_db.records["500"] = stored_page("500")
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        await connector.pages_sync_point.update_sync_point(
            generate_record_sync_point_key(RecordType.WEBPAGE.value, "confluence_pages", "ENG"),
            {"last_sync_time": "2024-04-01T00:00:00.000Z", "givenUpPages": json.dumps({"500": recent})},
        )

        await connector.run_sync()

        homepage_reads = [r for r in atlassian_api.calls("GET", f"{API}/content/500") if "homepage" not in str(r.url)]
        assert len(homepage_reads) == 1, "only the homepage lookup reads it; the backfill does not fetch it again"
        assert not any(r.external_record_id == "500" for b in records_db.record_batches for r in b)
        assert "p1" in saved(records_db, RecordType.CONFLUENCE_PAGE)

    async def test_a_given_up_homepage_that_was_never_saved_is_not_fetched_again(
        self, atlassian_api, records_db, checkpoints, search, monkeypatch
    ) -> None:
        def spaces(request: httpx.Request) -> httpx.Response:
            if AtlassianApiStub.query(request).get("expand") == "homepage":
                return json_response({"results": [{**space("ENG", 10), "homepage": {"id": 500, "title": "Home"}}]})
            return json_response(space_page([space("ENG", 10)]))

        atlassian_api.on("GET", f"{API}/space", spaces)
        atlassian_api.on("GET", f"{API}/content/500", content("500"))
        search.add("page", "ENG", 0, listing([content("500"), content("p1")]))
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        real_process = connector._process_webpage_with_update

        async def fails_for_homepage(item_data: dict[str, Any], *args: object, **kwargs: object) -> object:
            if str(item_data.get("id")) == "500":
                raise RuntimeError("could not build the homepage")
            return await real_process(item_data, *args, **kwargs)

        monkeypatch.setattr(connector, "_process_webpage_with_update", fails_for_homepage)
        for _ in range(5):
            await connector.run_sync()
        assert json.loads(checkpoints.values_for("confluence_pages/ENG")["givenUpPages"]) == {"500": "2024-05-01T10:00:00.000Z"}
        assert "500" not in records_db.records

        search.add("page", "ENG", 0, listing([content("p1")]))
        reads_before = len(atlassian_api.calls("GET", f"{API}/content/500"))
        await connector.run_sync()

        assert len(atlassian_api.calls("GET", f"{API}/content/500")) - reads_before == 1, (
            "only the space homepage lookup reads it; an unchanged given-up homepage is not backfilled"
        )
        assert "500" not in records_db.records


class TestSyncStopsLoudlyWhenItCannotStart:
    async def test_space_listing_error_is_not_mistaken_for_an_empty_site(self, atlassian_api, records_db, checkpoints) -> None:
        atlassian_api.on("GET", f"{API}/space", json_response({"message": "down"}, status=503))
        connector = await make_connector(atlassian_api, records_db, checkpoints)

        await connector.run_sync()

        assert records_db.record_groups == {}
        assert checkpoints.sync_points == {}

    async def test_init_failure_raises_instead_of_syncing_nothing(self, records_db, checkpoints) -> None:
        connector = ConfluenceDataCenterPersonalConnector(
            logging.getLogger("t"), records_db, checkpoints, FakeConfigService(CONNECTOR_ID, {}),
            CONNECTOR_ID, "personal", "creator-user-1",
        )
        with pytest.raises(RuntimeError, match="init failed"):
            await connector.run_sync()


async def read_stream(response: StreamingResponse) -> bytes:
    return b"".join([chunk async for chunk in response.body_iterator])


def stored_page(cid: str = "p1", revision: str = "1") -> WebpageRecord:
    return WebpageRecord(
        id=f"rec-{cid}", org_id="org-1", record_name=f"Title {cid}", record_type=RecordType.CONFLUENCE_PAGE,
        external_record_id=cid, external_revision_id=revision, version=0, origin="CONNECTOR", connector_name="CONFLUENCE DATA CENTER PERSONAL",
        connector_id=CONNECTOR_ID, record_group_type=RecordGroupType.CONFLUENCE_SPACES, external_record_group_id="10",
        mime_type="text/html",
    )


def stored_comment(cid: str = "c1", parent: str = "p1", parent_type: RecordType = RecordType.WEBPAGE, revision: str = "1") -> CommentRecord:
    return CommentRecord(
        id=f"rec-{cid}", org_id="org-1", record_name="Re: page", record_type=RecordType.COMMENT, external_record_id=cid,
        external_revision_id=revision, version=0, origin="CONNECTOR", connector_name="CONFLUENCE DATA CENTER PERSONAL", connector_id=CONNECTOR_ID,
        parent_external_record_id=parent, parent_record_type=parent_type, external_record_group_id="10",
        record_group_type=RecordGroupType.CONFLUENCE_SPACES, mime_type="text/html", author_source_id="u-1",
    )


def stored_file(aid: str = "att1", parent: str = "p1", parent_type: RecordType = RecordType.WEBPAGE, revision: str = "1") -> FileRecord:
    return FileRecord(
        id=f"rec-{aid}", org_id="org-1", record_name="report.pdf", record_type=RecordType.FILE, external_record_id=aid,
        external_revision_id=revision, version=0, origin="CONNECTOR", connector_name="CONFLUENCE DATA CENTER PERSONAL", connector_id=CONNECTOR_ID,
        parent_external_record_id=parent, parent_record_type=parent_type, external_record_group_id="10",
        record_group_type=RecordGroupType.CONFLUENCE_SPACES, mime_type="application/pdf", is_file=True, extension="pdf",
    )


class TestOpeningAPageOrFile:
    async def test_page_html_is_streamed_with_title_and_inlined_images(self, atlassian_api, records_db, checkpoints) -> None:
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        body = '<p>Hello</p><img src="/download/attachments/p1/diagram.png"><img src="https://elsewhere.example.org/x.png">'
        atlassian_api.on("GET", f"{API}/content/p1", {"id": "p1", "title": "Runbook", "body": {"export_view": {"value": body}}, "_links": {"base": BASE}})
        atlassian_api.on("GET", "/download/attachments/p1/diagram.png", httpx.Response(200, content=b"\x89PNG", headers={"content-type": "image/png"}))

        html = (await read_stream(await connector.stream_record(stored_page()))).decode()

        assert html.startswith("<h1>Runbook</h1>")
        assert "data:image/png;base64," in html
        assert "https://elsewhere.example.org/x.png" in html, "images from other sites are never fetched with our token"
        assert not any("elsewhere" in str(r.url) for r in atlassian_api.requests)

    async def test_rate_limited_page_fetch_waits_as_told_then_succeeds(self, atlassian_api, records_db, checkpoints, backoff_sleeps) -> None:
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        ok = json_response({"id": "p1", "title": "T", "body": {"export_view": {"value": "<p>x</p>"}}})
        atlassian_api.on("GET", f"{API}/content/p1", [json_response({}, status=429, headers={"Retry-After": "7"}), ok])

        html = (await read_stream(await connector.stream_record(stored_page()))).decode()

        assert "<p>x</p>" in html
        assert backoff_sleeps == [7.0]
        assert len(atlassian_api.calls("GET", f"{API}/content/p1")) == 2

    @pytest.mark.parametrize(
        ("status", "expected"),
        [(401, 409), (403, 403), (404, 404)],
        ids=["expired-token-asks-to-reconnect", "no-access-says-forbidden", "gone-says-not-found"],
    )
    async def test_source_errors_are_reported_honestly(self, atlassian_api, records_db, checkpoints, status, expected) -> None:
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        atlassian_api.on("GET", f"{API}/content/p1", json_response({}, status=status))

        with pytest.raises(HTTPException) as err:
            await connector.stream_record(stored_page())

        assert err.value.status_code == expected
        assert len(atlassian_api.calls("GET", f"{API}/content/p1")) == 1, "permanent errors are not retried"

    async def test_comment_html_is_streamed(self, atlassian_api, records_db, checkpoints) -> None:
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        atlassian_api.on("GET", f"{API}/content/c1", {"id": "c1", "body": {"export_view": {"value": "<p>LGTM</p>"}}, "_links": {"base": BASE}})

        html = (await read_stream(await connector.stream_record(stored_comment()))).decode()

        assert "<p>LGTM</p>" in html and "<h1>Re: page</h1>" in html

    async def test_attachment_bytes_are_streamed_after_a_transient_failure(
        self, atlassian_api, records_db, checkpoints, backoff_sleeps
    ) -> None:
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        atlassian_api.on("GET", f"{API}/content/att1", {"id": "att1", "_links": {"download": "/download/attachments/p1/report.pdf"}})
        payload = b"%PDF" + b"x" * 20000
        atlassian_api.on("GET", "/download/attachments/p1/report.pdf", [httpx.Response(502), httpx.Response(200, content=payload)])

        response = await connector.stream_record(stored_file())

        assert await read_stream(response) == payload
        assert len(backoff_sleeps) == 1

    async def test_attachment_without_download_link_is_not_found(self, atlassian_api, records_db, checkpoints) -> None:
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        atlassian_api.on("GET", f"{API}/content/att1", {"id": "att1", "_links": {}})

        with pytest.raises(HTTPException) as err:
            await read_stream(await connector.stream_record(stored_file()))
        assert err.value.status_code == 404

    @pytest.mark.parametrize(
        "download_link",
        ["/download/attachments/p1/report.pdf", "/confluence/download/attachments/p1/report.pdf"],
        ids=["relative-to-the-site-base", "already-carries-the-sub-path"],
    )
    async def test_attachment_download_keeps_the_sites_sub_path(self, atlassian_api, checkpoints, download_link) -> None:
        db = FakeRecordsDb()
        base = "https://intranet.example.com/confluence"
        config = {"auth": {"authType": "API_TOKEN", "baseUrl": base, "apiToken": FAKE_PAT}}
        connector = ConfluenceDataCenterPersonalConnector(
            logging.getLogger("t"), db, checkpoints, FakeConfigService(CONNECTOR_ID, config), CONNECTOR_ID, "personal", "u",
        )
        assert await connector.init()
        atlassian_api.install(connector.external_client.get_client())
        atlassian_api.on("GET", "/confluence/rest/api/content/att1", {"id": "att1", "_links": {"base": base, "context": "/confluence", "download": download_link}})
        atlassian_api.on("GET", "/confluence/download/attachments/p1/report.pdf", httpx.Response(200, content=b"%PDF"))

        try:
            data = await read_stream(await connector.stream_record(stored_file()))
        except HTTPException:
            data = None

        downloads = [r.url.path for r in atlassian_api.requests if "/download/" in r.url.path]
        assert set(downloads) == {"/confluence/download/attachments/p1/report.pdf"}
        assert data == b"%PDF"

    async def test_unknown_record_type_is_rejected(self, atlassian_api, records_db, checkpoints) -> None:
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        record = stored_page()
        record.record_type = RecordType.MAIL
        with pytest.raises(HTTPException) as err:
            await connector.stream_record(record)
        assert err.value.status_code == 400


class TestReindex:
    async def test_changed_items_are_refreshed_and_unchanged_ones_just_reindexed(self, atlassian_api, records_db, checkpoints) -> None:
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        records_db.records["p1"] = stored_page("p1")
        atlassian_api.on("GET", f"{API}/content/p1", {**content("p1"), "version": {"number": 4}, "ancestors": [{"id": "p0", "type": "page"}]})
        atlassian_api.on("GET", f"{API}/content/p2", {**content("p2"), "version": {"number": 1}})
        atlassian_api.on("GET", f"{API}/content/c1", {"id": "c1", "title": "Re", "version": {"number": 2, "by": {"userKey": "u-9"}, "when": "2024-06-01T00:00:00.000Z"}, "_links": {"base": BASE, "webui": "/c1"}})
        atlassian_api.on("GET", f"{API}/content/att1", {**attachment("att1"), "version": {"number": 3}})

        page, unchanged, comment, file = stored_page("p1"), stored_page("p2"), stored_comment("c1"), stored_file("att1")
        await connector.reindex_records([page, unchanged, comment, file])

        refreshed = {r.external_record_id: r for r in records_db.content_updates}
        assert set(refreshed) == {"p1", "c1", "att1"}
        assert refreshed["p1"].id == "rec-p1" and refreshed["p1"].external_revision_id == "4"
        assert refreshed["p1"].parent_external_record_id == "p0", "a move is picked up on reindex"
        assert refreshed["c1"].parent_node_id == "rec-p1"
        assert refreshed["att1"].parent_node_id == "rec-p1"
        assert [r.external_record_id for r in records_db.reindexed] == ["p2"]

    async def test_item_deleted_at_source_does_not_break_the_batch(self, atlassian_api, records_db, checkpoints) -> None:
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        atlassian_api.on("GET", f"{API}/content/p2", {**content("p2"), "version": {"number": 9}})

        await connector.reindex_records([stored_page("gone"), stored_page("p2")])

        assert [r.external_record_id for r in records_db.content_updates] == ["p2"]
        assert [r.external_record_id for r in records_db.reindexed] == ["gone"]

    async def test_reply_attachment_resolves_its_page_through_the_comment(self, atlassian_api, records_db, checkpoints) -> None:
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        records_db.records["c1"] = stored_comment("c1")
        atlassian_api.on("GET", f"{API}/content/att1", {**attachment("att1"), "version": {"number": 2}})
        atlassian_api.on("GET", f"{API}/content/c1", {"id": "c1", "container": {"type": "page", "id": "p1"}})

        await connector.reindex_records([stored_file("att1", parent="c1", parent_type=RecordType.COMMENT)])

        (updated,) = records_db.content_updates
        assert updated.parent_external_record_id == "c1"
        assert updated.parent_record_type == RecordType.COMMENT
        assert updated.parent_node_id == "rec-c1"

    async def test_reindex_refuses_to_run_before_init(self, records_db, checkpoints) -> None:
        connector = ConfluenceDataCenterPersonalConnector(
            logging.getLogger("t"), records_db, checkpoints, FakeConfigService(CONNECTOR_ID, {}), CONNECTOR_ID, "personal", "u",
        )
        with pytest.raises(Exception, match="not initialized"):
            await connector.reindex_records([stored_page()])


class TestFilterOptions:
    async def test_space_options_page_through_the_space_list(self, atlassian_api, records_db, checkpoints) -> None:
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        atlassian_api.on("GET", f"{API}/space", space_page([space("ENG", 10), space("OPS", 20)], next_start=2))

        first = await connector.get_filter_options("space_keys", limit=2)

        assert [(o.id, o.label) for o in first.options] == [("ENG", "ENG space"), ("OPS", "OPS space")]
        assert first.has_more and first.cursor == "2"

        atlassian_api.on("GET", f"{API}/space", space_page([space("HR", 30)]))
        second = await connector.get_filter_options("space_keys", limit=2, cursor=first.cursor)
        assert [o.id for o in second.options] == ["HR"] and second.has_more is False
        assert AtlassianApiStub.query(atlassian_api.requests[-1])["start"] == "2"

    async def test_space_search_uses_fuzzy_title_match(self, atlassian_api, records_db, checkpoints) -> None:
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        atlassian_api.on("GET", f"{API}/search", {"results": [{"space": {"key": "ENG", "name": "Engineering"}}], "_links": {}})

        options = await connector.get_filter_options("space_keys", search='Eng"ineering')

        assert [(o.id, o.label) for o in options.options] == [("ENG", "Engineering")]
        cql = AtlassianApiStub.query(atlassian_api.requests[-1])["cql"]
        assert cql.startswith("type=space and space.title ~") and 'Eng\\"ineering*' in cql

    async def test_page_and_blogpost_options(self, atlassian_api, records_db, checkpoints) -> None:
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        atlassian_api.on("GET", f"{API}/content/search", listing([content("p1")], next_start=1))
        atlassian_api.on("GET", f"{API}/search", {"results": [{"content": {"id": "b1", "title": "Launch", "type": "blogpost"}}], "_links": {}})

        pages = await connector.get_filter_options("page_ids")
        blogs = await connector.get_filter_options("blogpost_ids", search="Laun")

        assert [(o.id, o.label) for o in pages.options] == [("p1", "Title p1")] and pages.cursor == "1"
        assert [o.id for o in blogs.options] == ["b1"]

    async def test_options_error_is_raised_not_hidden(self, atlassian_api, records_db, checkpoints) -> None:
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        atlassian_api.on("GET", f"{API}/space", json_response({}, status=500))
        with pytest.raises(ApiCallError) as raised:
            await connector.get_filter_options("space_keys")
        assert raised.value.status_code == 500
        with pytest.raises(ValueError):
            await connector.get_filter_options("labels")


class TestCommentAttachments:
    @staticmethod
    def _comment(cid: str, body: str = "") -> dict[str, Any]:
        return {
            "id": cid,
            "title": f"Re: {cid}",
            "version": {"number": 1, "when": "2024-05-02T10:00:00.000Z", "by": {"userKey": "u-1"}},
            "body": {"storage": {"value": body}},
            "_links": {"webui": f"/c/{cid}"},
        }

    async def test_files_attached_to_a_comment_hang_off_that_comment(self, atlassian_api, records_db, checkpoints, search) -> None:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1")]))
        atlassian_api.on("GET", f"{API}/content/p1/child/comment", {"results": [self._comment("c1")], "_links": {"base": BASE}})
        atlassian_api.on("GET", f"{API}/content/c1/child/attachment", {"results": [attachment("att-c", "log.txt", "text/plain")], "_links": {"base": BASE}})
        filters = {"indexing": {"values": {"page_attachments": {"operator": "is", "type": "boolean", "value": False}}}}
        connector = await make_connector(atlassian_api, records_db, checkpoints, filters=filters)

        await connector.run_sync()

        f = records_db.records["att-c"]
        assert f.parent_external_record_id == "c1"
        assert f.parent_record_type == RecordType.COMMENT
        assert f.parent_node_id == records_db.records["c1"].id
        assert f.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value

    async def test_image_embedded_in_a_reply_is_synced_under_the_reply(self, atlassian_api, records_db, checkpoints, search) -> None:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1")]))
        atlassian_api.on("GET", f"{API}/content/p1/child/comment", {"results": [self._comment("c1")], "_links": {"base": BASE}})
        embed = '<ac:image><ri:attachment ri:filename="Shot.PNG" /></ac:image>'
        atlassian_api.on("GET", f"{API}/content/c1/child/comment", {"results": [self._comment("c1-r", embed)], "_links": {"base": BASE}})
        atlassian_api.on("GET", f"{API}/content/c1-r/child/attachment", [
            {"results": [], "_links": {"base": BASE}},
            {"results": [attachment("att-s", "shot.png", "image/png")], "_links": {"base": BASE}},
        ])
        connector = await make_connector(atlassian_api, records_db, checkpoints)

        await connector.run_sync()

        f = records_db.records["att-s"]
        assert f.parent_external_record_id == "c1-r"
        assert f.parent_node_id == records_db.records["c1-r"].id

    async def test_page_image_shown_in_a_comment_is_saved_once_under_the_page(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1", attachments=[attachment("att1", "diagram.png", "image/png")])]))
        embed = '<ac:image><ri:attachment ri:filename="diagram.png" /></ac:image>'
        atlassian_api.on("GET", f"{API}/content/p1/child/comment", {"results": [self._comment("c1", embed)], "_links": {"base": BASE}})
        atlassian_api.on("GET", f"{API}/content/c1/child/comment", {"results": [self._comment("c1-r", embed)], "_links": {"base": BASE}})
        connector = await make_connector(atlassian_api, records_db, checkpoints)

        await connector.run_sync()

        saved_copies = [r for batch in records_db.record_batches for r in batch if r.external_record_id == "att1"]
        assert len(saved_copies) == 1
        assert saved_copies[0].parent_external_record_id == "p1"


class TestMoreReindexShapes:
    async def test_changed_blogpost_is_refreshed(self, atlassian_api, records_db, checkpoints) -> None:
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        atlassian_api.on("GET", f"{API}/content/b1", {**content("b1", ctype="blogpost"), "version": {"number": 5}})
        blog = stored_page("b1")
        blog.record_type = RecordType.CONFLUENCE_BLOGPOST

        await connector.reindex_records([blog])

        (updated,) = records_db.content_updates
        assert updated.record_type == RecordType.CONFLUENCE_BLOGPOST and updated.version == 1

    async def test_changed_inline_reply_keeps_its_parent_comment(self, atlassian_api, records_db, checkpoints) -> None:
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        records_db.records["p1"] = stored_page("p1")
        atlassian_api.on("GET", f"{API}/content/c2", {
            "id": "c2", "title": "Re", "container": {"type": "page", "id": "p1"},
            "ancestors": [{"type": "page", "id": "p1"}, {"type": "comment", "id": "c1"}],
            "version": {"number": 3, "by": {"username": "jdoe"}, "when": "2024-06-01T00:00:00.000Z"},
            "extensions": {"location": "inline", "resolution": {"resolved": False}, "inlineProperties": {"originalSelection": "word"}},
            "_links": {"base": BASE, "webui": "/c2"},
        })
        reply = stored_comment("c2", parent="p1")
        reply.record_type = RecordType.INLINE_COMMENT

        await connector.reindex_records([reply])

        (updated,) = records_db.content_updates
        assert updated.record_type == RecordType.INLINE_COMMENT
        assert updated.parent_external_record_id == "c1"
        assert updated.resolution_status == "open" and updated.comment_selection == "word"
        assert updated.author_source_id == "jdoe"
        assert updated.weburl == f"{BASE}/c2"


async def test_switching_off_comment_indexing_is_respected(
    atlassian_api: AtlassianApiStub, records_db: FakeRecordsDb, checkpoints: FakeCheckpointStore, search: ContentSearch
) -> None:
    stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
    search.add("page", "ENG", 0, listing([content("p1")]))
    reply = {"id": "c1", "title": "Re", "version": {"number": 1, "by": {"userKey": "u-1"}}}
    filters = {"indexing": {"values": {"page_comments": {"operator": "is", "type": "boolean", "value": False}}}}
    connector = await make_connector(atlassian_api, records_db, checkpoints, filters=filters)
    atlassian_api.on("GET", f"{API}/content/p1/child/comment", {"results": [reply], "_links": {"base": BASE}})

    await connector.run_sync()

    assert records_db.records["c1"].indexing_status == ProgressStatus.AUTO_INDEX_OFF.value


def count_group_reads(db: RemovalRecordsDb) -> list[str]:
    """Records each first-page read of a space's stored records."""
    reads: list[str] = []
    original = db.get_records_in_record_group

    async def counting(
        connector_id: str, external_group_id: str, limit: int, after_key: Optional[str] = None, **kwargs: object
    ) -> list[Any]:
        if after_key is None:
            reads.append(external_group_id)
        return await original(connector_id, external_group_id, limit, after_key, **kwargs)

    db.get_records_in_record_group = counting
    return reads


def footer_comment(cid: str) -> dict[str, Any]:
    return {
        "id": cid,
        "title": f"Re: {cid}",
        "version": {"number": 1, "when": "2024-05-02T10:00:00.000Z", "by": {"userKey": "u-42"}},
        "extensions": {"location": "footer"},
        "_links": {"webui": f"/comment/{cid}"},
    }


class TestRemovalFromSource:
    """What leaves Confluence, or the sync filters, leaves PipesHub; a failed read removes nothing."""

    PAGES = ("page", "ENG")

    @staticmethod
    async def _synced(atlassian_api, records_db, checkpoints, search) -> ConfluenceDataCenterPersonalConnector:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        atlassian_api.on("GET", f"{API}/content/p2/child/comment", {"results": [footer_comment("c1")], "_links": {"base": BASE}})
        search.add("page", "ENG", 0, listing([
            content("p1"), content("p2", attachments=[attachment("a2")]), content("p3", ancestors=[{"id": "p2"}]),
        ]))
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        await connector.run_sync()
        assert {"p1", "p2", "a2", "c1", "p3"} <= set(records_db.records)
        search.add("page", "ENG", 0, listing([]))
        return connector

    @staticmethod
    def _hold(checkpoints) -> str:
        key = next(k for k in checkpoints.sync_points if k.endswith("confluence_pages/ENG"))
        checkpoints.sync_points[key]["last_sync_time"] = "2024-01-01T00:00:00.000Z"
        return "2024-01-01T00:00:00.000Z"

    async def test_a_trashed_page_leaves_with_its_files_and_comments_and_its_child_page_stays(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        connector = await self._synced(atlassian_api, records_db, checkpoints, search)
        search.existing[self.PAGES] = [content("p1"), content("p3", ancestors=[{"id": "p1"}])]

        await connector.run_sync()

        assert not {"p2", "a2", "c1"} & set(records_db.records)
        assert records_db.records["p3"].parent_external_record_id is None
        assert "p1" in records_db.records

    async def test_a_trashed_page_and_its_trashed_comment_the_source_no_longer_has_are_removed(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        """The scans list the trash and the delete accepts a trashed root, so nothing stays behind for good."""
        connector = await self._synced(atlassian_api, records_db, checkpoints, search)
        for external_id in ("p2", "c1"):
            records_db.records[external_id].is_deleted = True
        search.existing[self.PAGES] = [content("p1"), content("p3", ancestors=[{"id": "p1"}])]

        await connector.run_sync()

        assert not {"p2", "a2", "c1"} & set(records_db.records)
        assert {"p1", "p3"} <= set(records_db.records)

    async def test_a_space_with_a_trashed_page_finishes_its_removal(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        connector = await self._synced(atlassian_api, records_db, checkpoints, search)
        stub_spaces(atlassian_api, space_page([space("ENG", 10), space("HR", 20)]))
        await connector.run_sync()
        records_db.records["p2"].is_deleted = True
        stub_spaces(atlassian_api, space_page([space("HR", 20)]))

        await connector.run_sync()

        assert "10" not in records_db.record_groups
        assert not any(r.external_record_group_id == "10" for r in records_db.records.values())
        scope = checkpoints.values_for("confluence_space_scope/all")
        assert (scope["space_ids"], scope["pending"]) == (["20"], []), "the removal finished"

    async def test_a_page_the_account_can_no_longer_see_is_removed_and_returns_when_visible_again(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        connector = await self._synced(atlassian_api, records_db, checkpoints, search)
        search.existing[self.PAGES] = [content("p2"), content("p3", ancestors=[{"id": "p2"}])]
        await connector.run_sync()
        assert "p1" not in records_db.records

        search.existing[self.PAGES] = [content("p1"), content("p2"), content("p3", ancestors=[{"id": "p2"}])]

        def by_id(request: httpx.Request) -> httpx.Response:
            cql = AtlassianApiStub.query(request)["cql"]
            search.cql.append(cql)
            return json_response(listing([content("p1")] if "id in (p1)" in cql else []))

        search.cql.clear()
        atlassian_api.on("GET", f"{API}/content/search", by_id)
        await connector.run_sync()

        assert "p1" in records_db.records
        asked = [c for c in search.cql if "id in (p1)" in c]
        assert asked and all("lastModified >" not in c and "ancestor in" not in c for c in asked)

    async def test_a_page_that_keeps_failing_when_synced_by_id_is_counted_and_given_up_on(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        connector = await self._synced(atlassian_api, records_db, checkpoints, search)
        # Outside the search window, so only the by-id sync ever reads it.
        search.existing[self.PAGES] = [content("p1"), content("p2"), content("p3", ancestors=[{"id": "p2"}])]
        del records_db.records["p2"]
        records_db.fail_lookup_for = {"p2"}

        def by_id(request: httpx.Request) -> httpx.Response:
            cql = AtlassianApiStub.query(request)["cql"]
            search.cql.append(cql)
            return json_response(listing([content("p2")] if "id in (p2)" in cql else []))

        atlassian_api.on("GET", f"{API}/content/search", by_id)
        held = self._hold(checkpoints)

        for attempt in range(1, 5):
            await connector.run_sync()
            stored = checkpoints.values_for("confluence_pages/ENG")
            assert json.loads(stored["failedPages"]) == {"p2": attempt}
            assert stored["last_sync_time"] == held, "a page that failed to save holds the checkpoint"

        await connector.run_sync()
        assert json.loads(checkpoints.values_for("confluence_pages/ENG")["givenUpPages"]) == {"p2": "2024-05-01T10:00:00.000Z"}

        for _ in range(2):
            search.cql.clear()
            await connector.run_sync()
            stored = checkpoints.values_for("confluence_pages/ENG")
            assert not [c for c in search.cql if "id in (p2)" in c], "an unchanged given-up page is not synced by id again"
            assert stored["last_sync_time"] > held
            assert json.loads(stored["givenUpPages"]) == {"p2": "2024-05-01T10:00:00.000Z"}, "kept until it changes"

    async def test_a_page_listed_without_a_title_holds_the_checkpoint_until_given_up_and_is_never_removed(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        connector = await self._synced(atlassian_api, records_db, checkpoints, search)
        held = self._hold(checkpoints)
        untitled = {**content("p2", version=2), "title": ""}
        search.add("page", "ENG", 0, listing([untitled]))

        for attempt in range(1, 5):
            search.cql.clear()
            await connector.run_sync()
            stored = checkpoints.values_for("confluence_pages/ENG")
            assert [c for c in search.cql if c.startswith("type=page")], "it is read again"
            assert stored["last_sync_time"] == held, "an item that could not be saved holds the checkpoint"
            assert json.loads(stored.get("failedPages") or "{}") == {"p2": attempt}

        await connector.run_sync()

        stored = checkpoints.values_for("confluence_pages/ENG")
        assert stored["last_sync_time"] > held, "one untitled page does not freeze the space"
        assert json.loads(stored["failedPages"]) == {}
        assert json.loads(stored["givenUpPages"]) == {"p2": "2024-05-01T10:00:00.000Z"}

        moved = stored["last_sync_time"]
        await connector.run_sync()

        stored = checkpoints.values_for("confluence_pages/ENG")
        assert stored["last_sync_time"] >= moved and json.loads(stored["failedPages"]) == {}, "given up, so not held again"
        assert records_db.records["p2"].record_name == "Title p2", "the stored page still exists, so it is kept as it was"

    async def test_the_stored_space_is_read_once_for_its_pages_and_blog_posts(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        connector = await self._synced(atlassian_api, records_db, checkpoints, search)
        search.add("blogpost", "ENG", 0, listing([content("b1", ctype="blogpost")]))
        await connector.run_sync()
        assert "b1" in records_db.records
        search.add("blogpost", "ENG", 0, listing([]))
        search.existing[self.PAGES] = [content("p1"), content("p3", ancestors=[{"id": "p1"}])]
        search.existing[("blogpost", "ENG")] = []
        reads = count_group_reads(records_db)

        await connector.run_sync()

        assert len(reads) == 1, "one read of the space serves both its pages and its blog posts"
        assert not {"p2", "b1"} & set(records_db.records), "both types are still brought in line from it"

    async def test_an_archived_page_the_account_can_see_is_kept(self, atlassian_api, records_db, checkpoints, search) -> None:
        connector = await self._synced(atlassian_api, records_db, checkpoints, search)
        search.existing[self.PAGES] = [content("p2"), content("p3", ancestors=[{"id": "p2"}])]
        search.archived["ENG"] = [content("p1")]

        await connector.run_sync()

        assert "p1" in records_db.records

    @pytest.mark.parametrize("answer", [
        pytest.param(json_response({"message": "busy"}, status=503), id="server-error"),
        pytest.param(json_response({"message": "no results list"}), id="no-results-list"),
        pytest.param(json_response(listing([], next_start=25)), id="empty-page-pointing-further"),
    ])
    async def test_a_listing_that_cannot_be_read_removes_nothing_and_holds_the_checkpoint(
        self, atlassian_api, records_db, checkpoints, search, answer
    ) -> None:
        connector = await self._synced(atlassian_api, records_db, checkpoints, search)
        held = self._hold(checkpoints)
        search.add("page", "ENG", 0, listing([content("p1", version=2)]))
        search.existing[self.PAGES] = answer

        await connector.run_sync()

        assert {"p1", "p2", "p3"} <= set(records_db.records)
        assert checkpoints.values_for("confluence_pages/ENG")["last_sync_time"] == held

    async def test_a_failed_delete_holds_the_checkpoint_and_the_next_sync_finishes_it(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        connector = await self._synced(atlassian_api, records_db, checkpoints, search)
        held = self._hold(checkpoints)
        search.add("page", "ENG", 0, listing([content("p1", version=2)]))
        search.existing[self.PAGES] = [content("p1"), content("p3", ancestors=[{"id": "p1"}])]
        records_db.fail_delete_for = {"p2"}

        await connector.run_sync()
        assert "p2" in records_db.records
        assert checkpoints.values_for("confluence_pages/ENG")["last_sync_time"] == held

        records_db.fail_delete_for = set()
        await connector.run_sync()
        assert "p2" not in records_db.records
        assert checkpoints.values_for("confluence_pages/ENG")["last_sync_time"] != held

    async def test_a_narrowed_page_filter_removes_the_page_and_the_pages_below_it(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        connector = await self._synced(atlassian_api, records_db, checkpoints, search)
        connector.config_service.config["filters"] = {
            "sync": {"values": {"page_ids": {"operator": "not_in", "type": "list", "value": ["p2"]}}}
        }
        checkpoints.sync_points.clear()
        search.add("page", "ENG", 0, listing([content("p1")]))

        await connector.run_sync()

        assert "p1" in records_db.records
        assert not {"p2", "a2", "c1", "p3"} & set(records_db.records)

    async def test_a_narrowed_space_filter_removes_the_space_and_its_checkpoints(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        connector = await self._synced(atlassian_api, records_db, checkpoints, search)
        stub_spaces(atlassian_api, space_page([space("ENG", 10), space("HR", 20)]))
        await connector.run_sync()
        connector.config_service.config["filters"] = {
            "sync": {"values": {"space_keys": {"operator": "not_in", "type": "list", "value": ["ENG"]}}}
        }
        checkpoints.sync_points.clear()
        await connector.pages_sync_point.update_sync_point(
            generate_record_sync_point_key(RecordType.WEBPAGE.value, "confluence_pages", "ENG"),
            {"failedPages": json.dumps({"p2": 2}), "givenUpPages": json.dumps({"p3": "version:3"})},
        )

        await connector.run_sync()

        assert "10" not in records_db.record_groups and "20" in records_db.record_groups
        assert not {"p1", "p2", "p3"} & set(records_db.records)
        stored = checkpoints.values_for("confluence_pages/ENG")
        assert stored["last_sync_time"] == ""
        # A space listed again is read afresh: no page keeps the attempts or give-up of before.
        assert not stored.get("failedPages") and not stored.get("givenUpPages")

    async def test_a_space_filter_that_leaves_out_every_listed_space_removes_them_and_completes(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        connector = await self._synced(atlassian_api, records_db, checkpoints, search)
        connector.config_service.config["filters"] = {
            "sync": {"values": {"space_keys": {"operator": "not_in", "type": "list", "value": ["ENG"]}}}
        }

        await connector.run_sync()

        assert "10" not in records_db.record_groups
        assert not {"p1", "p2", "p3"} & set(records_db.records)
        assert connector.full_sync_coverage().complete is True, "the filters leaving every space out is no failed read"

    async def test_a_listed_space_that_fails_to_process_keeps_its_records(
        self, atlassian_api, records_db, checkpoints, search, monkeypatch
    ) -> None:
        connector = await self._synced(atlassian_api, records_db, checkpoints, search)
        stub_spaces(atlassian_api, space_page([space("ENG", 10), space("HR", 20)]))
        real_transform = connector._transform_to_space_record_group

        def fails_for_eng(space_data: dict[str, Any], base_url: str | None = None) -> object:
            if space_data.get("key") == "ENG":
                raise RuntimeError("could not build the space")
            return real_transform(space_data, base_url)

        monkeypatch.setattr(connector, "_transform_to_space_record_group", fails_for_eng)
        checkpoints.sync_points.clear()

        await connector.run_sync()

        assert "10" in records_db.record_groups
        assert {"p1", "p2", "p3"} <= set(records_db.records), "a space Confluence listed is not treated as gone"

    async def test_a_space_with_no_records_left_is_removed_with_no_type_docs_behind(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        connector = await self._synced(atlassian_api, records_db, checkpoints, search)
        eng_ids = {r.id for r in records_db.records.values()}
        stub_spaces(atlassian_api, space_page([space("ENG", 10), space("HR", 20)]))
        await connector.run_sync()
        assert "20" in records_db.record_groups

        stub_spaces(atlassian_api, space_page([space("HR", 20)]))
        await connector.run_sync()
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        await connector.run_sync()

        assert "20" not in records_db.record_groups, "HR never had a record, and is removed all the same"
        assert eng_ids and not eng_ids & records_db.type_docs, "ENG's records went with their type docs"

    async def test_a_listed_space_without_an_id_keeps_the_stored_spaces(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        connector = await self._synced(atlassian_api, records_db, checkpoints, search)
        eng_without_id = {k: v for k, v in space("ENG", 10).items() if k != "id"}
        stub_spaces(atlassian_api, space_page([eng_without_id, space("HR", 20)]))
        checkpoints.sync_points.clear()

        await connector.run_sync()

        assert "10" in records_db.record_groups
        assert {"p1", "p2", "p3"} <= set(records_db.records), "a space listed without its id is not treated as gone"

    @pytest.mark.parametrize("answer", [
        pytest.param(json_response({"message": "busy"}, status=503), id="failed"),
        pytest.param(space_page([]), id="empty"),
    ])
    async def test_a_space_listing_that_is_empty_or_failed_removes_no_space(
        self, atlassian_api, records_db, checkpoints, search, answer
    ) -> None:
        connector = await self._synced(atlassian_api, records_db, checkpoints, search)
        stub_spaces(atlassian_api, answer)

        await connector.run_sync()

        assert "10" in records_db.record_groups
        assert {"p1", "p2"} <= set(records_db.records)
        assert connector.full_sync_coverage().complete is False

    async def test_a_homepage_the_filters_leave_out_is_not_backfilled(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        def spaces(request: httpx.Request) -> httpx.Response:
            if AtlassianApiStub.query(request).get("expand") == "homepage":
                return json_response({"results": [{**space("ENG", 10), "homepage": {"id": 500, "title": "Home"}}]})
            return json_response(space_page([space("ENG", 10)]))

        atlassian_api.on("GET", f"{API}/space", spaces)
        atlassian_api.on("GET", f"{API}/content/500", content("500"))
        search.add("page", "ENG", 0, listing([content("p1")]))
        search.existing[self.PAGES] = [content("p1"), content("500")]
        filters = {"sync": {"values": {"page_ids": {"operator": "in", "type": "list", "value": ["p1"]}}}}
        connector = await make_connector(atlassian_api, records_db, checkpoints, filters=filters)

        await connector.run_sync()
        await connector.run_sync()

        assert "500" not in records_db.records
        assert records_db.deleted == []


class TestAFullSyncUnlinksOnlyWhatLeftConfluence:
    """A full sync takes the links of every stored record it did not write. What is still in
    Confluence keeps them, whether the sync read it, kept it as stored, or could not read it."""

    @staticmethod
    async def _full_sync(connector, records_db, checkpoints) -> set[str]:
        checkpoints.sync_points.clear()  # the full sync's prep deletes the checkpoints
        records_db.kept_records.clear()
        graph = await run_full_sync(connector, records_db)
        return set().union(*unlinked_by_full_sync(graph, records_db).values())

    @staticmethod
    async def _synced(
        atlassian_api, records_db, checkpoints, search, *pages: dict[str, Any]
    ) -> ConfluenceDataCenterPersonalConnector:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing(list(pages)))
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        await connector.run_sync()
        return connector

    async def test_files_and_comments_gone_from_confluence_are_unlinked_and_nothing_else(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        comments = f"{API}/content/p1/child/comment"
        atlassian_api.on("GET", comments, {"results": [footer_comment("c1"), footer_comment("c2")], "_links": {"base": BASE}})
        connector = await self._synced(
            atlassian_api, records_db, checkpoints, search,
            content("p1", attachments=[attachment("a1"), attachment("a2")]), content("p2"),
        )
        assert {"p1", "a1", "a2", "c1", "c2", "p2"} <= set(records_db.records)
        search.add("page", "ENG", 0, listing([content("p1", attachments=[attachment("a1")]), content("p2")]))
        atlassian_api.on("GET", comments, {"results": [footer_comment("c1")], "_links": {"base": BASE}})

        unlinked = await self._full_sync(connector, records_db, checkpoints)

        assert unlinked & {"p1", "a1", "c1", "p2", "10"} == set()
        assert unlinked & {"a2", "c2"} == {"a2", "c2"}, "what left Confluence loses its links"

    @pytest.mark.parametrize("by_id, gone, complete", [
        (content("p2"), False, True),
        (json_response({"message": "No content found with id"}, status=404), True, True),
        (json_response({"message": "busy"}, status=503), False, False),
    ], ids=["still-there", "gone", "unreadable"])
    async def test_a_stored_page_the_search_missed_is_read_by_id_before_the_unlink(
        self, atlassian_api, records_db, checkpoints, search, by_id, gone, complete
    ) -> None:
        connector = await self._synced(
            atlassian_api, records_db, checkpoints, search, content("p1"), content("p2", attachments=[attachment("a2")]),
        )
        search.add("page", "ENG", 0, listing([content("p1")]))  # the search index is behind: it misses p2
        search.existing[("page", "ENG")] = [content("p1"), content("p2")]  # the database still lists p2 as current
        atlassian_api.on("GET", f"{API}/content/p2", by_id)

        unlinked = await self._full_sync(connector, records_db, checkpoints)

        assert unlinked & {"p2", "a2"} == ({"p2", "a2"} if gone else set())
        assert connector.full_sync_coverage().complete is complete

    async def test_an_archived_page_keeps_its_links_with_its_files_and_comments(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        atlassian_api.on("GET", f"{API}/content/p1/child/comment", {"results": [footer_comment("c1")], "_links": {"base": BASE}})
        connector = await self._synced(
            atlassian_api, records_db, checkpoints, search,
            content("p1", attachments=[attachment("a1")]), content("p2", attachments=[attachment("a2")]),
        )
        assert {"p1", "a1", "c1", "a2"} <= set(records_db.records)
        search.add("page", "ENG", 0, listing([content("p2")]))  # the search leaves archived pages out
        search.existing[("page", "ENG")] = [content("p2")]
        search.archived["ENG"] = [content("p1")]

        unlinked = await self._full_sync(connector, records_db, checkpoints)

        assert unlinked & {"p1", "a1", "c1"} == set(), "an archived page is still in Confluence"
        assert unlinked & {"a2"} == {"a2"}

    async def test_an_archived_page_keeps_the_space_access_without_a_restriction_read(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        connector = await self._synced(
            atlassian_api, records_db, checkpoints, search,
            content("p1", attachments=[attachment("a1")]), content("p2"),
        )
        search.add("page", "ENG", 0, listing([content("p2")]))
        search.existing[("page", "ENG")] = [content("p2")]
        search.archived["ENG"] = [content("p1")]

        unlinked = await self._full_sync(connector, records_db, checkpoints)

        assert not [r for r in atlassian_api.requests if "/restriction" in r.url.path], "its pages carry no restrictions"
        assert records_db.record_permissions["p1"] == [] and records_db.records["p1"].inherit_permissions is True
        assert unlinked & {"p1", "a1"} == set()
        assert connector.full_sync_coverage().complete is True

    async def test_an_archived_page_whose_stored_files_cannot_be_read_keeps_everything_linked(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        connector = await self._synced(
            atlassian_api, records_db, checkpoints, search,
            content("p1", attachments=[attachment("a1")]), content("p2", attachments=[attachment("a2")]),
        )
        search.add("page", "ENG", 0, listing([content("p2")]))
        search.existing[("page", "ENG")] = [content("p2")]
        search.archived["ENG"] = [content("p1")]
        read_children = records_db.get_records_by_parent

        async def failing_under_p1(connector_id: str, parent_external_record_id: str, *args: object, **kwargs: object) -> list[Any]:
            if parent_external_record_id == "p1":
                raise RuntimeError("graph unavailable")
            return await read_children(connector_id, parent_external_record_id, *args, **kwargs)

        records_db.get_records_by_parent = failing_under_p1

        unlinked = await self._full_sync(connector, records_db, checkpoints)

        assert connector.full_sync_coverage().complete is False
        assert unlinked == set()

    async def test_a_space_listing_cut_short_unlinks_no_space(self, atlassian_api, records_db, checkpoints, search) -> None:
        spaces = {
            "0": json_response(space_page([space("ENG", 10)], next_start=25)),
            "1": json_response(space_page([space("HR", 20)])),
        }
        atlassian_api.on("GET", f"{API}/space", lambda r: spaces[AtlassianApiStub.query(r).get("start", "0")])
        search.add("page", "ENG", 0, listing([content("p1")]))
        search.add("page", "HR", 0, listing([content("h1", space_key="HR", space_id=20)]))
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        await connector.run_sync()
        assert "20" in records_db.record_groups and "h1" in records_db.records
        spaces["1"] = json_response({"message": "busy"}, status=503)

        unlinked = await self._full_sync(connector, records_db, checkpoints)

        assert unlinked & {"20", "h1"} == set(), "a space the listing did not reach may still be there"
        assert connector.full_sync_coverage().complete is False

    async def test_a_page_listing_cut_short_unlinks_no_page(self, atlassian_api, records_db, checkpoints, search) -> None:
        stub_spaces(atlassian_api, space_page([space("ENG", 10)]))
        search.add("page", "ENG", 0, listing([content("p1")], next_start=50))
        search.add("page", "ENG", 1, listing([content("p2")]))
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        await connector.run_sync()
        assert {"p1", "p2"} <= set(records_db.records)
        search.add("page", "ENG", 1, json_response({"message": "busy"}, status=503))

        unlinked = await self._full_sync(connector, records_db, checkpoints)

        assert unlinked & {"p2"} == set()

    async def test_a_page_that_failed_to_save_keeps_its_links(self, atlassian_api, records_db, checkpoints, search) -> None:
        connector = await self._synced(
            atlassian_api, records_db, checkpoints, search, content("p1", attachments=[attachment("a1")]), content("p2"),
        )
        records_db.fail_lookup_for = {"p1"}

        unlinked = await self._full_sync(connector, records_db, checkpoints)

        assert unlinked & {"p1", "a1"} == set()

    async def test_attachments_whose_listing_failed_keep_their_links(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        files = f"{API}/content/p1/child/attachment"
        atlassian_api.on("GET", files, {"results": [attachment("a1"), attachment("a2")], "_links": {"base": BASE}})
        connector = await self._synced(
            atlassian_api, records_db, checkpoints, search, content("p1", attachments=[attachment("a1")], attachment_total=2),
        )
        assert {"a1", "a2"} <= set(records_db.records)
        atlassian_api.on("GET", files, json_response({"message": "busy"}, status=503))

        unlinked = await self._full_sync(connector, records_db, checkpoints)

        assert unlinked & {"a1", "a2"} == set()
        assert connector.full_sync_coverage().complete is False

    async def test_comments_whose_listing_failed_keep_their_links(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        comments = f"{API}/content/p1/child/comment"
        atlassian_api.on("GET", comments, {"results": [footer_comment("c1")], "_links": {"base": BASE}})
        atlassian_api.on("GET", f"{API}/content/c1/child/comment", {"results": [footer_comment("r1")], "_links": {"base": BASE}})
        connector = await self._synced(atlassian_api, records_db, checkpoints, search, content("p1"))
        assert {"c1", "r1"} <= set(records_db.records)
        atlassian_api.on("GET", comments, json_response({"message": "busy"}, status=503))

        unlinked = await self._full_sync(connector, records_db, checkpoints)

        assert unlinked & {"c1", "r1"} == set()
        assert connector.full_sync_coverage().complete is False

    async def test_replies_whose_listing_failed_keep_their_links(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        replies = f"{API}/content/c1/child/comment"
        atlassian_api.on("GET", f"{API}/content/p1/child/comment", {"results": [footer_comment("c1")], "_links": {"base": BASE}})
        atlassian_api.on("GET", replies, {"results": [footer_comment("r1")], "_links": {"base": BASE}})
        connector = await self._synced(atlassian_api, records_db, checkpoints, search, content("p1"))
        assert {"c1", "r1"} <= set(records_db.records)
        atlassian_api.on("GET", replies, json_response({"message": "busy"}, status=503))

        unlinked = await self._full_sync(connector, records_db, checkpoints)

        assert unlinked & {"c1", "r1"} == set()
        assert connector.full_sync_coverage().complete is False

    async def test_a_comment_that_failed_to_process_keeps_its_links(
        self, atlassian_api, records_db, checkpoints, search, monkeypatch
    ) -> None:
        atlassian_api.on("GET", f"{API}/content/p1/child/comment", {"results": [footer_comment("c1")], "_links": {"base": BASE}})
        connector = await self._synced(atlassian_api, records_db, checkpoints, search, content("p1"))
        assert "c1" in records_db.records
        real_normalize = connector._normalize_v1_comment_for_transform

        def fails_for_c1(comment_data: dict[str, Any], comment_type: str) -> dict[str, Any]:
            if str(comment_data.get("id")) == "c1":
                raise RuntimeError("could not read the comment")
            return real_normalize(comment_data, comment_type)

        monkeypatch.setattr(connector, "_normalize_v1_comment_for_transform", fails_for_c1)

        unlinked = await self._full_sync(connector, records_db, checkpoints)

        assert unlinked & {"c1"} == set()
        assert connector.full_sync_coverage().complete is False

    async def test_a_comment_without_an_author_keeps_the_run_complete(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        authorless = {**footer_comment("cx"), "version": {"number": 1, "when": "2024-05-02T10:00:00.000Z"}}
        atlassian_api.on(
            "GET", f"{API}/content/p1/child/comment", {"results": [footer_comment("c1"), authorless], "_links": {"base": BASE}}
        )
        connector = await self._synced(
            atlassian_api, records_db, checkpoints, search, content("p1", attachments=[attachment("a1"), attachment("a2")]),
        )
        search.add("page", "ENG", 0, listing([content("p1", attachments=[attachment("a1")])]))

        unlinked = await self._full_sync(connector, records_db, checkpoints)

        assert "cx" not in records_db.records
        assert connector.full_sync_coverage().complete is True, "a comment skipped for its shape is skipped every run"
        assert unlinked & {"p1", "a1", "c1", "a2"} == {"a2"}

    async def test_a_database_listing_that_cannot_be_read_keeps_the_space_linked(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        connector = await self._synced(
            atlassian_api, records_db, checkpoints, search,
            content("p1", attachments=[attachment("a1"), attachment("a2")]), content("p2"),
        )
        search.add("page", "ENG", 0, listing([content("p1", attachments=[attachment("a1")]), content("p2")]))
        search.existing[("page", "ENG")] = json_response({"message": "busy"}, status=503)

        unlinked = await self._full_sync(connector, records_db, checkpoints)

        assert unlinked == set()
        assert connector.full_sync_coverage().complete is False

    async def test_a_page_whose_delete_failed_is_still_unlinked(
        self, atlassian_api, records_db, checkpoints, search
    ) -> None:
        connector = await self._synced(
            atlassian_api, records_db, checkpoints, search,
            content("p1", attachments=[attachment("a1")]), content("p2", attachments=[attachment("a2")]),
        )
        search.add("page", "ENG", 0, listing([content("p1", attachments=[attachment("a1")])]))
        search.existing[("page", "ENG")] = [content("p1")]
        records_db.fail_delete_for = {"p2"}

        unlinked = await self._full_sync(connector, records_db, checkpoints)

        assert "p2" in records_db.records
        assert connector.full_sync_coverage().complete is True, "p2 left Confluence; only its delete failed"
        assert unlinked & {"p1", "a1", "p2", "a2"} == {"p2", "a2"}

    async def test_each_full_sync_reports_its_own_coverage(self, atlassian_api, records_db, checkpoints, search) -> None:
        connector = await self._synced(
            atlassian_api, records_db, checkpoints, search,
            content("p1", attachments=[attachment("a1"), attachment("a2")]),
        )
        search.existing[("page", "ENG")] = json_response({"message": "busy"}, status=503)

        await self._full_sync(connector, records_db, checkpoints)
        assert connector.full_sync_coverage().complete is False

        del search.existing[("page", "ENG")]
        search.add("page", "ENG", 0, listing([content("p1", attachments=[attachment("a1")])]))
        unlinked = await self._full_sync(connector, records_db, checkpoints)

        assert connector.full_sync_coverage().complete is True
        assert unlinked & {"p1", "a1", "a2"} == {"a2"}

    async def test_an_archived_page_the_filters_now_leave_out_is_removed_not_kept(
        self, atlassian_api, records_db, checkpoints, search, monkeypatch
    ) -> None:
        connector = await self._synced(
            atlassian_api, records_db, checkpoints, search, content("p1", attachments=[attachment("a1")]), content("p2"),
        )
        p1 = records_db.records["p1"].id
        search.add("page", "ENG", 0, listing([content("p2")]))
        search.existing[("page", "ENG")] = [content("p2")]
        search.archived["ENG"] = [content("p1")]
        filtered_out = connector._listed_item_filtered_out
        monkeypatch.setattr(
            connector, "_listed_item_filtered_out", lambda item_id, *args: item_id == "p1" or filtered_out(item_id, *args)
        )

        await self._full_sync(connector, records_db, checkpoints)

        assert "p1" not in records_db.records
        assert p1 not in records_db.kept_records, "a page being removed is not also kept"
        assert connector.full_sync_coverage().complete is True

    @staticmethod
    async def _synced_with_homepage(atlassian_api, records_db, checkpoints, search) -> tuple[Any, dict[str, Any]]:
        answers: dict[str, Any] = {"homepage": json_response({"results": [{**space("ENG", 10), "homepage": {"id": 500, "title": "Home"}}]})}

        def spaces(request: httpx.Request) -> httpx.Response:
            if AtlassianApiStub.query(request).get("expand") != "homepage":
                return json_response(space_page([space("ENG", 10)]))
            if isinstance(answers["homepage"], Exception):
                raise answers["homepage"]
            return answers["homepage"]

        atlassian_api.on("GET", f"{API}/space", spaces)
        atlassian_api.on("GET", f"{API}/content/500", content("500"))
        search.add("page", "ENG", 0, listing([content("p1")]))
        search.existing[("page", "ENG")] = [content("p1"), content("500")]
        connector = await make_connector(atlassian_api, records_db, checkpoints)
        await connector.run_sync()
        assert "500" in records_db.records
        return connector, answers

    @pytest.mark.parametrize("failure", ["error-status", "raises"])
    async def test_a_stored_homepage_whose_space_cannot_be_read_keeps_its_links(
        self, atlassian_api, records_db, checkpoints, search, failure
    ) -> None:
        connector, answers = await self._synced_with_homepage(atlassian_api, records_db, checkpoints, search)
        answers["homepage"] = (
            httpx.ConnectError("connection reset") if failure == "raises" else json_response({"message": "busy"}, status=503)
        )

        unlinked = await self._full_sync(connector, records_db, checkpoints)

        assert connector.full_sync_coverage().complete is False
        assert unlinked & {"500", "p1"} == set()

    @pytest.mark.parametrize("failure", ["error-status", "unparsable"])
    async def test_a_stored_homepage_whose_backfill_failed_keeps_its_links(
        self, atlassian_api, records_db, checkpoints, search, failure
    ) -> None:
        connector, _ = await self._synced_with_homepage(atlassian_api, records_db, checkpoints, search)
        atlassian_api.on("GET", f"{API}/content/500", unparsable_backfill if failure == "unparsable" else json_response({"message": "busy"}, status=503))

        unlinked = await self._full_sync(connector, records_db, checkpoints)

        assert connector.full_sync_coverage().complete is False
        assert unlinked & {"500", "p1"} == set()

    @pytest.mark.parametrize("failure", [
        "page-file-fails", "files-raise", "comment-file-lookup-fails", "reply-fails",
        "comments-raise", "replies-raise", "comments-bad-cursor", "replies-bad-cursor",
    ])
    async def test_a_file_comment_or_reply_left_unread_unlinks_nothing(
        self, atlassian_api, records_db, checkpoints, search, failure
    ) -> None:
        files, comments, replies = (
            f"{API}/content/p1/child/attachment", f"{API}/content/p1/child/comment", f"{API}/content/c1/child/comment"
        )
        atlassian_api.on("GET", files, {"results": [attachment("a1"), attachment("a2")], "_links": {"base": BASE}})
        atlassian_api.on("GET", comments, {"results": [footer_comment("c1")], "_links": {"base": BASE}})
        atlassian_api.on("GET", replies, {"results": [footer_comment("r1")], "_links": {"base": BASE}})
        atlassian_api.on(
            "GET", f"{API}/content/c1/child/attachment", {"results": [attachment("ca1")], "_links": {"base": BASE}}
        )
        connector = await self._synced(
            atlassian_api, records_db, checkpoints, search, content("p1", attachments=[attachment("a1")], attachment_total=2),
        )
        assert {"p1", "a1", "a2", "c1", "r1", "ca1"} <= set(records_db.records)

        def unreachable(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection reset", request=request)

        listings = {"files": (files, "a1"), "comments": (comments, "c1"), "replies": (replies, "r1")}
        lookups = {"page-file-fails": "a1", "comment-file-lookup-fails": "ca1", "reply-fails": "r1"}
        listing_of, _, how = failure.partition("-")
        if failure in lookups:
            records_db.fail_lookup_for = {lookups[failure]}
        elif how == "raise":
            atlassian_api.on("GET", listings[listing_of][0], unreachable)
        else:
            path, cid = listings[listing_of]
            atlassian_api.on(
                "GET", path, {"results": [footer_comment(cid)], "_links": {"base": BASE, "next": f"{path}?cursor=abc"}}
            )

        unlinked = await self._full_sync(connector, records_db, checkpoints)

        assert connector.full_sync_coverage().complete is False
        assert unlinked & {"p1", "a1", "a2", "c1", "r1", "ca1"} == set()
