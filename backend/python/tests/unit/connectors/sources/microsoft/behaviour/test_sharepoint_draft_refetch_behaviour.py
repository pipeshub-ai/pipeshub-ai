"""SharePoint libraries that keep drafts from readers: what a sync stores and indexes again, over a fake SharePoint.

The content of a file or page is the version a reader sees (``draft_visibility``). Which version that is can change
while the bytes stay the same: a draft is published or rejected, or the library starts or stops hiding drafts. The sync
must then index the item again, and an item no reader sees (never published) must not be listed at all.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx
import pytest
from fastapi import HTTPException
from ms_graph_fakes import (
    FakeCheckpointStore,
    FakeRecordsDb,
    MicrosoftCloudStub,
    graph_error,
    json_response,
    page,
)
from sharepoint_behaviour_fakes import (
    DRIVE_ID,
    LIBRARY_REST,
    LIST_ID,
    ROOT_ITEM_ID,
    SITE_ID,
    SITE_PAGES_REST,
    SITE_URL,
    delta_path,
    delta_url,
    drive_path,
    drive_payload,
    file_item,
    guid_etag,
    ready_connector,
    rest_body,
    rest_results,
    root_item,
    route_sharepoint_http,
    serve_item,
    serve_library_permissions,
    serve_site_pages_permissions,
    site_payload,
    site_record_group,
)

from app.connectors.sources.microsoft.sharepoint_online import (
    connector as sharepoint_module,
)
from app.connectors.sources.microsoft.sharepoint_online.connector import NOT_REINDEXED
from app.connectors.sources.microsoft.sharepoint_online.draft_visibility import (
    DraftState,
)
from app.models.entities import FileRecord, RecordGroupType, SharePointPageRecord

if TYPE_CHECKING:
    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

PAGES = f"/v1.0/sites/{SITE_ID}/pages"
WEB_REST = "/sites/eng/_api/web"
EDITORS_ONLY = {"EnableMinorVersions": True, "EnableModeration": False, "DraftVersionVisibility": 1}
ANY_READER = {"EnableMinorVersions": True, "EnableModeration": False, "DraftVersionVisibility": 0}
NO_DRAFTS = {"EnableMinorVersions": False, "EnableModeration": False, "DraftVersionVisibility": 0}
APPROVAL_ONLY = {"EnableMinorVersions": False, "EnableModeration": True, "DraftVersionVisibility": 2}
REFUSED, PENDING = 1, 2
UID = {
    "i1": "a1b2c3d4-0000-4000-8000-000000000001",
    "i2": "a1b2c3d4-0000-4000-8000-000000000002",
    "i3": "a1b2c3d4-0000-4000-8000-000000000003",
}
PAGE_ID = "b1b2c3d4-0000-4000-8000-0000000000aa"


# How an item loses the last version readers see: SharePoint numbers what is taken back as a draft again.
GONE_FOR_READERS = pytest.mark.parametrize(("label", "versions"), [
    ("0.2", ["0.2", "0.1"]), ("1.1", ["1.1", "1.0"]), ("1.1", ["1.1"]),
], ids=["taken back", "taken back with an older version in its history", "its only major version was deleted"])


@pytest.fixture
def api(cloud: MicrosoftCloudStub, monkeypatch: pytest.MonkeyPatch) -> MicrosoftCloudStub:
    route_sharepoint_http(monkeypatch, cloud)
    cloud.on("GET", drive_path(), page([drive_payload()]))
    cloud.on("GET", f"/v1.0/drives/{DRIVE_ID}/root", root_item())
    cloud.on("GET", PAGES, page([]))
    cloud.on("GET", "/v1.0/sites", page([]))
    cloud.on("GET", f"/v1.0/sites/{SITE_ID}", site_payload())
    cloud.on("GET", f"/v1.0/sites/{SITE_ID}/sites", page([]))
    serve_library_permissions(cloud)
    serve_site_pages_permissions(cloud)
    return cloud


@pytest.fixture
async def connector(api: MicrosoftCloudStub, db: FakeRecordsDb, checkpoints: FakeCheckpointStore) -> SharePointConnector:
    connector = await ready_connector(api, db, checkpoints)
    await connector._get_all_sites()
    return connector


def library(api: MicrosoftCloudStub, settings: dict) -> None:
    api.on("GET", LIBRARY_REST, rest_body({"Id": LIST_ID, "HasUniqueRoleAssignments": False, **settings}))


def pages_library(api: MicrosoftCloudStub, settings: dict) -> None:
    api.on("GET", SITE_PAGES_REST, rest_body({"HasUniqueRoleAssignments": False, **settings}))


def item_state(api: MicrosoftCloudStub, unique_id: str, settings: dict, label: str, versions: list[str] | dict[str, str],
               *, status: int = 0, taken_back: bool = False) -> None:
    """An item's newest version (``label``) and its ``versions``, newest first, with the title of each when given as a
    dict. The newest major one under a draft is published, unless the item was taken back."""
    item = f"{WEB_REST}/GetFileById('{unique_id}')/ListItemAllFields"
    api.on("GET", item, rest_body({"OData__UIVersionString": label, "OData__ModerationStatus": status, "ParentList": settings}))
    titles = versions if isinstance(versions, dict) else {}
    published = next((v for v in versions if v != label and v.endswith(".0") and not taken_back), None)
    api.on("GET", f"{item}/versions", rest_results(*[
        {"VersionLabel": v, "IsCurrentVersion": v in (label, published), **({"Title": titles[v]} if v in titles else {})}
        for v in versions]))


def file_state(api: MicrosoftCloudStub, item_id: str, settings: dict, label: str, versions: list[str], **more: object) -> None:
    item_state(api, UID[item_id], settings, label, versions, **more)


def page_state(api: MicrosoftCloudStub, settings: dict, label: str, versions: list[str] | dict[str, str], **more: object) -> None:
    item_state(api, PAGE_ID, settings, label, versions, **more)


def draft_file(item_id: str, *, version: int, xor: str = "h1") -> dict:
    return file_item(item_id, f"{item_id}.pdf", etag=guid_etag(UID[item_id], version), xor=xor)


def seed_file(db: FakeRecordsDb, connector: SharePointConnector, item_id: str, *, version: int, xor: str = "h1") -> None:
    db.seed_record(FileRecord(
        id=f"rec-{item_id}", record_name=f"{item_id}.pdf", record_type="FILE", record_group_type=RecordGroupType.DRIVE,
        external_record_id=item_id, external_revision_id=guid_etag(UID[item_id], version), version=0,
        origin="CONNECTOR", connector_name=connector.connector_name, connector_id=connector.connector_id,
        is_file=True, extension="pdf", quick_xor_hash=xor, size_in_bytes=1,
        parent_external_record_id=f"{DRIVE_ID}:root:{ROOT_ITEM_ID}",
    ))


def seed_page(db: FakeRecordsDb, connector: SharePointConnector, *, etag: str) -> None:
    db.seed_record(SharePointPageRecord(
        id="rec-page", record_name="Plan - Eng", record_type="SHAREPOINT_PAGE",
        record_group_type=RecordGroupType.SHAREPOINT_SITE, external_record_group_id=SITE_ID,
        external_record_id=PAGE_ID, external_revision_id=etag, version=0, origin="CONNECTOR",
        connector_name=connector.connector_name, connector_id=connector.connector_id,
    ))


def site_page(etag: str, *, title: str = "Plan") -> dict:
    return {"@odata.type": "#microsoft.graph.sitePage", "id": PAGE_ID, "name": "Plan.aspx", "title": title,
            "eTag": etag, "webUrl": f"{SITE_URL}/SitePages/Plan.aspx",
            "createdDateTime": "2024-02-01T00:00:00Z", "lastModifiedDateTime": "2024-02-01T00:00:00Z"}


def listed_as(listed: dict, level: str, version: str) -> dict:
    """A page with what the listing says of its current version."""
    return {**listed, "publishingState": {"level": level, "versionId": version}}


def delta_pages(api: MicrosoftCloudStub, pages_by_token: dict) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return json_response(pages_by_token[api.query(request).get("token")])

    api.on("GET", delta_path(), handler)


def tokens(api: MicrosoftCloudStub) -> list[str | None]:
    return [api.query(r).get("token") for r in api.calls("GET", delta_path())]


def reindexed(db: FakeRecordsDb) -> list[str]:
    return [r.external_record_id for r in db.content_updates]


async def sync_site(connector: SharePointConnector, *, groups_read: bool = False) -> None:
    """One run's sync of the site: its per-run reads (draft settings among them) start empty, as in ``run_sync``. Only a run that
    has read the site's groups lists a library again for what it is owed."""
    connector._reset_permission_caches()
    if groups_read:
        connector._site_groups_read.add(SITE_ID)
    await connector._sync_site_content(site_record_group(connector))


class TestFiles:
    async def test_a_library_that_starts_hiding_drafts_reads_every_file_again(self, connector, api, db) -> None:
        # Draft 1.1 was indexed while readers could see drafts; nothing about the file changes after.
        seed_file(db, connector, "i1", version=3)
        serve_item(api, "i1", [])
        delta_pages(api, {None: page([draft_file("i1", version=3)], delta_link=delta_url("d1")),
                          "d1": page([], delta_link=delta_url("d2"))})
        library(api, ANY_READER)
        await sync_site(connector)
        assert reindexed(db) == []

        library(api, EDITORS_ONLY)
        file_state(api, "i1", EDITORS_ONLY, "1.1", ["1.1", "1.0"])
        await sync_site(connector)
        await sync_site(connector)

        # The second run reads the changes, then lists the library in full and indexes the file again (now from 1.0); the
        # third does not.
        assert tokens(api) == [None, "d1", None, "d1"]
        assert reindexed(db) == ["i1"]

    async def test_the_first_run_reads_again_what_a_library_hiding_drafts_holds(self, connector, api, db) -> None:
        # Stored before drafts were told apart: the indexed text may be a draft.
        seed_file(db, connector, "i1", version=3)
        serve_item(api, "i1", [])
        delta_pages(api, {None: page([draft_file("i1", version=3)], delta_link=delta_url("d1"))})
        library(api, EDITORS_ONLY)
        file_state(api, "i1", EDITORS_ONLY, "1.1", ["1.1", "1.0"])

        await sync_site(connector)

        assert reindexed(db) == ["i1"]

    async def test_a_publish_that_keeps_the_bytes_is_indexed_again(self, connector, api, db) -> None:
        seed_file(db, connector, "i1", version=3)
        serve_item(api, "i1", [])
        delta_pages(api, {None: page([draft_file("i1", version=3)], delta_link=delta_url("d1")),
                          "d1": page([draft_file("i1", version=4)], delta_link=delta_url("d2"))})
        library(api, EDITORS_ONLY)
        file_state(api, "i1", EDITORS_ONLY, "1.1", ["1.1", "1.0"])
        await sync_site(connector)
        db.content_updates.clear()

        file_state(api, "i1", EDITORS_ONLY, "2.0", ["2.0", "1.0"])  # published: new eTag, same bytes
        await sync_site(connector)

        assert reindexed(db) == ["i1"]

    async def test_source_fields_are_read_from_the_version_readers_see(self, connector, api, db) -> None:
        asked: list[tuple[str, str | None]] = []
        passed_over: list[str] = []

        class Reader:
            def skip(self, drive_id: str, item_id: str) -> None:
                passed_over.append(item_id)

            def new_sync(self) -> None:
                return None

            async def fields_for(self, drive_id: str, item_id: str, held: dict, *, changed: bool,
                                 version: str | None = None,
                                 revision: str | None = None) -> dict:
                asked.append((item_id, version))
                return held

        connector._item_metadata = Reader()
        serve_item(api, "i1", [])
        delta_pages(api, {None: page([draft_file("i1", version=3)], delta_link=delta_url("d1"))})
        library(api, EDITORS_ONLY)
        file_state(api, "i1", EDITORS_ONLY, "2.1", ["2.1", "2.0", "1.0"])

        await sync_site(connector)

        assert asked == [("i1", "2.0")]

        # Named again: readers still see 2.0 of the one, and nothing of the other, which was never published.
        delta_pages(api, {"d1": page([draft_file("i1", version=3), draft_file("i2", version=1)], delta_link=delta_url("d2"))})
        serve_item(api, "i2", [])
        file_state(api, "i2", EDITORS_ONLY, "0.1", ["0.1"])
        passed_over.clear()

        await sync_site(connector)

        assert asked == [("i1", "2.0")] and passed_over == ["i1", "i2"], "the reader is told, and keeps nothing for them"

    async def test_a_new_eTag_in_a_library_without_drafts_is_not_a_reindex(self, connector, api, db) -> None:
        seed_file(db, connector, "i1", version=3)
        serve_item(api, "i1", [])
        delta_pages(api, {None: page([draft_file("i1", version=4)], delta_link=delta_url("d1"))})
        library(api, NO_DRAFTS)

        await sync_site(connector)

        assert reindexed(db) == []
        assert api.calls("GET", f"{WEB_REST}/GetFileById('{UID['i1']}')/ListItemAllFields") == []

    async def test_a_file_never_published_is_not_listed(self, connector, api, db) -> None:
        serve_item(api, "i2", [])
        delta_pages(api, {None: page([draft_file("i2", version=2)], delta_link=delta_url("d1"))})
        library(api, EDITORS_ONLY)
        file_state(api, "i2", EDITORS_ONLY, "0.2", ["0.2", "0.1"])

        await sync_site(connector)

        assert "i2" not in db.records

    @GONE_FOR_READERS
    async def test_a_stored_file_readers_no_longer_see_is_removed(self, connector, api, db, label, versions) -> None:
        seed_file(db, connector, "i3", version=3)
        serve_item(api, "i3", [])
        delta_pages(api, {None: page([draft_file("i3", version=4)], delta_link=delta_url("d1"))})
        library(api, EDITORS_ONLY)
        file_state(api, "i3", EDITORS_ONLY, label, versions, taken_back=True)

        await sync_site(connector)

        assert "i3" not in db.records
        assert db.deleted == ["rec-i3"]

    async def test_a_file_whose_draft_state_cannot_be_read_waits(self, connector, api, db, checkpoints) -> None:
        serve_item(api, "i2", [])
        delta_pages(api, {None: page([draft_file("i2", version=2)], delta_link=delta_url("d1"))})
        library(api, EDITORS_ONLY)  # the item's own state is not served: SharePoint answers 404

        await sync_site(connector)

        assert "i2" not in db.records
        assert not (checkpoints.values_for(f"{SITE_ID}/{DRIVE_ID}") or {}).get("deltaLink"), "the next run lists it again"

    async def test_a_file_that_fails_from_the_first_run_on_leaves_the_others_to_be_read(self, connector, api, db) -> None:
        for item_id in UID:
            serve_item(api, item_id, [])
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/i1/versions/1.0/content",
               httpx.Response(302, headers={"Location": "https://download.example/i1/1.0"}))
        delta_pages(api, {None: page([draft_file(item_id, version=3) for item_id in UID], delta_link=delta_url("d1"))})
        library(api, EDITORS_ONLY)
        file_state(api, "i1", EDITORS_ONLY, "1.1", ["1.1", "1.0"])
        file_state(api, "i3", EDITORS_ONLY, "1.0", ["1.0"])
        api.on("GET", f"{WEB_REST}/GetFileById('{UID['i2']}')/ListItemAllFields", graph_error(403, "accessDenied"))

        for _ in range(2):
            await sync_site(connector)
            assert await connector.get_signed_url(db.records["i1"]) == "https://download.example/i1/1.0"
            assert await connector.get_signed_url(db.records["i3"]) == "https://download.example/i3"
            assert "i2" not in db.records and not connector._health.complete

        file_state(api, "i2", EDITORS_ONLY, "1.0", ["1.0"])
        await sync_site(connector)
        assert "i2" in db.records

    @pytest.mark.parametrize(("stored_in", "stays"), [(DRIVE_ID, False), ("b!other", True)],
                             ids=["it was deleted", "it moved to a library that was read before"])
    async def test_a_file_gone_before_its_draft_state_is_read(self, connector, api, db, checkpoints, stored_in, stays) -> None:
        """Moved into a folder that is deleted at once, say: the next change list names the folder alone."""
        library(api, EDITORS_ONLY)
        file_state(api, "i2", EDITORS_ONLY, "1.0", ["1.0"])
        serve_item(api, "i2", [])
        delta_pages(api, {None: page([draft_file("i2", version=1)], delta_link=delta_url("d1")),
                          "d1": page([draft_file("i2", version=2)], delta_link=delta_url("d2"))})
        await sync_site(connector)
        db.records["i2"].external_record_group_id = stored_in

        for path in (f"/v1.0/drives/{DRIVE_ID}/items/i2", f"{WEB_REST}/GetFileById('{UID['i2']}')/ListItemAllFields"):
            api.on("GET", path, graph_error(404, "itemNotFound"))
        await sync_site(connector)

        assert ("i2" in db.records) == stays
        assert checkpoints.values_for(f"{SITE_ID}/{DRIVE_ID}")["deltaLink"] == delta_url("d2")

    async def test_unreadable_library_settings_check_each_changed_file(self, connector, api, db) -> None:
        serve_item(api, "i2", [])
        delta_pages(api, {None: page([draft_file("i2", version=2)], delta_link=delta_url("d1"))})
        def settings_refused(request: httpx.Request) -> httpx.Response:
            # The library's permissions read; its draft settings do not.
            if "DraftVersionVisibility" in api.query(request).get("$select", ""):
                return httpx.Response(503)
            return json_response(rest_body({"Id": LIST_ID, "HasUniqueRoleAssignments": False}))

        api.on("GET", LIBRARY_REST, settings_refused)
        file_state(api, "i2", EDITORS_ONLY, "0.2", ["0.2", "0.1"])

        await sync_site(connector)

        assert "i2" not in db.records


    @pytest.mark.parametrize(("before", "after"), [
        (EDITORS_ONLY, ANY_READER), (EDITORS_ONLY, NO_DRAFTS),
        ({**EDITORS_ONLY, "EnableModeration": True}, {**EDITORS_ONLY, "DraftVersionVisibility": 0}),
    ], ids=["drafts are shown", "minor versions are switched off", "approval is switched off, and drafts are shown"])
    async def test_a_library_that_stops_hiding_drafts_reads_every_file_again(self, connector, api, db, before, after) -> None:
        # 1.0 was indexed while drafts were hidden; readers now see the draft 1.1, and no change list names the file.
        seed_file(db, connector, "i1", version=3)
        serve_item(api, "i1", [])
        delta_pages(api, {None: page([draft_file("i1", version=3)], delta_link=delta_url("d1")),
                          "d1": page([], delta_link=delta_url("d2"))})
        library(api, before)
        file_state(api, "i1", before, "1.1", ["1.1", "1.0"])
        await sync_site(connector)
        db.content_updates.clear()

        library(api, after)
        file_state(api, "i1", after, "1.1", ["1.1", "1.0"])
        await sync_site(connector)

        assert tokens(api) == [None, "d1", None]
        assert reindexed(db) == ["i1"]
        assert await connector.get_signed_url(db.records["i1"]) == "https://download.example/i1"

    @pytest.mark.parametrize("status", [PENDING, REFUSED], ids=["it waits", "it was refused"])
    async def test_a_file_waiting_for_approval_keeps_its_last_approved_version(self, connector, api, db, status) -> None:
        # Approval without minor versions: the edit is 2.0, readers still see 1.0.
        seed_file(db, connector, "i1", version=3)
        serve_item(api, "i1", [])
        delta_pages(api, {None: page([draft_file("i1", version=4)], delta_link=delta_url("d1"))})
        library(api, APPROVAL_ONLY)
        file_state(api, "i1", APPROVAL_ONLY, "2.0", ["2.0", "1.0"], status=status)

        await sync_site(connector)

        assert "i1" in db.records
        assert reindexed(db) == ["i1"]
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/i1/versions/1.0/content",
               httpx.Response(302, headers={"Location": "https://download.example/i1/1.0"}))
        assert await connector.get_signed_url(db.records["i1"]) == "https://download.example/i1/1.0"

    async def test_settings_an_item_was_read_under_that_differ_make_the_next_run_read_all(
        self, connector, api, db, checkpoints,
    ) -> None:
        # The run starts with drafts hidden; when the edited file is read, readers may see drafts (the admin changed
        # it meanwhile). Whatever was indexed may follow either, so the next run reads the library in full.
        seed_file(db, connector, "i1", version=3)
        serve_item(api, "i1", [])
        listing = {None: page([draft_file("i1", version=3)], delta_link=delta_url("d1")),
                   "d1": page([draft_file("i1", version=4)], delta_link=delta_url("d2")),
                   "d2": page([], delta_link=delta_url("d2"))}
        delta_pages(api, listing)
        library(api, EDITORS_ONLY)
        file_state(api, "i1", EDITORS_ONLY, "1.1", ["1.1", "1.0"])
        await sync_site(connector)
        file_state(api, "i1", ANY_READER, "1.2", ["1.2", "1.1", "1.0"])  # the library as the item read sees it
        await sync_site(connector)
        db.content_updates.clear()

        listing[None] = page([draft_file("i1", version=4)], delta_link=delta_url("d2"))  # nothing changes at the source
        file_state(api, "i1", EDITORS_ONLY, "1.2", ["1.2", "1.1", "1.0"])
        await sync_site(connector)

        assert tokens(api) == [None, "d1", "d2", None]
        assert reindexed(db) == ["i1"]

    async def test_settings_that_change_during_the_listing_make_the_next_run_read_all(
        self, connector, api, db, checkpoints,
    ) -> None:
        reads: list[dict] = [EDITORS_ONLY, ANY_READER]  # read at the start of the run, then after its listing

        def settings(request: httpx.Request) -> httpx.Response:
            if "DraftVersionVisibility" in api.query(request).get("$select", ""):
                return json_response(rest_body(reads.pop(0) if reads else EDITORS_ONLY))
            return json_response(rest_body({"Id": LIST_ID, "HasUniqueRoleAssignments": False}))

        api.on("GET", LIBRARY_REST, settings)
        seed_file(db, connector, "i1", version=3)
        serve_item(api, "i1", [])
        delta_pages(api, {None: page([draft_file("i1", version=3)], delta_link=delta_url("d1")),
                          "d1": page([], delta_link=delta_url("d2"))})
        file_state(api, "i1", EDITORS_ONLY, "1.1", ["1.1", "1.0"])
        await sync_site(connector)
        db.content_updates.clear()

        await sync_site(connector)

        assert tokens(api) == [None, "d1", None]
        assert reindexed(db) == ["i1"]


    async def test_drafts_shown_in_a_window_no_sync_saw_wait_for_the_next_sync(self, connector, api, db) -> None:
        # The sync read the library hiding drafts; the admin then shows them and the indexer fetches before any sync.
        serve_item(api, "i1", [])
        delta_pages(api, {None: page([draft_file("i1", version=3)], delta_link=delta_url("d1")),
                          "d1": page([], delta_link=delta_url("d2"))})
        library(api, EDITORS_ONLY)
        file_state(api, "i1", EDITORS_ONLY, "1.1", ["1.1", "1.0"])
        await sync_site(connector)
        library(api, ANY_READER)
        file_state(api, "i1", ANY_READER, "1.1", ["1.1", "1.0"])

        with pytest.raises(HTTPException) as refused:
            await connector.get_signed_url(db.records["i1"])
        assert (refused.value.status_code, (refused.value.headers or {}).get("Retry-After")) == (429, "300")

        await sync_site(connector)  # keeps the settings that show drafts: the fetch tried again reads the draft
        assert await connector.get_signed_url(db.records["i1"]) == "https://download.example/i1"

    async def test_a_fetch_while_the_settings_read_fails_waits_for_the_next_sync(self, connector, api, db) -> None:
        # The library shows drafts now, but the run could not read its settings: nothing kept says so yet.
        serve_item(api, "i1", [])
        delta_pages(api, {None: page([draft_file("i1", version=3)], delta_link=delta_url("d1")),
                          "d1": page([draft_file("i1", version=4)], delta_link=delta_url("d2")),
                          "d2": page([], delta_link=delta_url("d3"))})
        library(api, EDITORS_ONLY)
        file_state(api, "i1", EDITORS_ONLY, "1.1", ["1.1", "1.0"])
        await sync_site(connector)

        def settings_refused(request: httpx.Request) -> httpx.Response:
            if "DraftVersionVisibility" in api.query(request).get("$select", ""):
                return httpx.Response(403)
            return json_response(rest_body({"Id": LIST_ID, "HasUniqueRoleAssignments": False}))

        api.on("GET", LIBRARY_REST, settings_refused)
        file_state(api, "i1", ANY_READER, "1.2", ["1.2", "1.1", "1.0"])
        await sync_site(connector)
        with pytest.raises(HTTPException) as refused:
            await connector.get_signed_url(db.records["i1"])
        assert refused.value.status_code == 429

        library(api, ANY_READER)
        await sync_site(connector)
        assert await connector.get_signed_url(db.records["i1"]) == "https://download.example/i1"

    async def test_settings_changed_after_the_last_item_read_make_the_next_run_read_all(
        self, connector, api, db,
    ) -> None:
        # The end-of-listing settings read alone sees the change: no item is read in that run.
        reads = [EDITORS_ONLY, EDITORS_ONLY, EDITORS_ONLY, ANY_READER]  # run 1 start and end, run 2 start and end

        def settings(request: httpx.Request) -> httpx.Response:
            if "DraftVersionVisibility" in api.query(request).get("$select", ""):
                return json_response(rest_body(reads.pop(0) if reads else EDITORS_ONLY))
            return json_response(rest_body({"Id": LIST_ID, "HasUniqueRoleAssignments": False}))

        api.on("GET", LIBRARY_REST, settings)
        seed_file(db, connector, "i1", version=3)
        serve_item(api, "i1", [])
        delta_pages(api, {None: page([draft_file("i1", version=3)], delta_link=delta_url("d1")),
                          "d1": page([], delta_link=delta_url("d2")), "d2": page([], delta_link=delta_url("d2"))})
        file_state(api, "i1", EDITORS_ONLY, "1.1", ["1.1", "1.0"])
        await sync_site(connector)  # first run: reads all, keeps the settings
        await sync_site(connector)  # nothing listed; the settings changed during it
        db.content_updates.clear()

        await sync_site(connector)

        assert tokens(api) == [None, "d1", "d2", None]
        assert reindexed(db) == ["i1"]

    async def test_drafts_are_hidden_at_once_in_a_library_that_is_owed_a_listing(self, connector, api, db) -> None:
        # Microsoft gives no answer about the stored i3, so the library is owed another listing when it starts hiding drafts.
        for item_id in ("i1", "i2", "i3"):
            seed_file(db, connector, item_id, version=3)
            db.records[item_id].external_record_group_id = DRIVE_ID
            serve_item(api, item_id, [])
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/i3", graph_error(403, "accessDenied"))
        files = [draft_file("i1", version=3), draft_file("i2", version=3)]
        delta_pages(api, {None: page(files, delta_link=delta_url("d1")), "d1": page([], delta_link=delta_url("d2")),
                          "d2": page([], delta_link=delta_url("d2"))})
        library(api, ANY_READER)
        await sync_site(connector)
        assert reindexed(db) == []

        library(api, EDITORS_ONLY)  # which drafts readers see of i2 is not served
        file_state(api, "i1", EDITORS_ONLY, "1.1", ["1.1", "1.0"])
        await sync_site(connector)
        assert tokens(api) == [None, "d1", None]
        assert reindexed(db) == ["i1"]

        # It was listed under these settings: for i2 and i3 it keeps the pace of what is owed.
        await sync_site(connector)
        assert tokens(api) == [None, "d1", None, "d2"]
        assert reindexed(db) == ["i1"]

    async def test_a_file_unread_under_unread_settings_is_listed_for_again(self, connector, api, db, checkpoints) -> None:
        """What is noted for it names no settings then, and is stored all the same."""
        for item_id in ("i1", "i2"):
            serve_item(api, item_id, [])
        delta_pages(api, {None: page([draft_file("i1", version=2)], delta_link=delta_url("d1"))})
        await sync_site(connector)
        link = checkpoints.values_for(f"{SITE_ID}/{DRIVE_ID}")
        link["readWith"] = None  # as before an update that lists each library in full once
        delta_pages(api, {None: page([draft_file("i1", version=2), draft_file("i2", version=2)], delta_link=delta_url("d2")),
                          "d1": page([], delta_link=delta_url("d1"))})

        def settings_refused(request: httpx.Request) -> httpx.Response:
            if "DraftVersionVisibility" in api.query(request).get("$select", ""):
                return httpx.Response(503)
            return json_response(rest_body({"Id": LIST_ID, "HasUniqueRoleAssignments": False}))

        api.on("GET", LIBRARY_REST, settings_refused)
        api.on("GET", f"{WEB_REST}/GetFileById('{UID['i2']}')/ListItemAllFields", httpx.Response(503))
        await sync_site(connector, groups_read=True)
        assert "i2" not in db.records
        assert link["owed"][0] == 1 and link["owedDrafts"] is None and link["deltaLink"] == delta_url("d1")

        library(api, EDITORS_ONLY)
        for item_id in ("i1", "i2"):
            file_state(api, item_id, EDITORS_ONLY, "1.0", ["1.0"])
        await sync_site(connector, groups_read=True)
        assert "i2" in db.records and not link["owed"] and link["deltaLink"] == delta_url("d2")

    @pytest.mark.parametrize("noted", [[4, 0, 0], [4, 0, 0, None], [4, 0, 0, "the settings, as a digest"]], ids=["", "no settings", "settings"])
    async def test_what_an_earlier_version_noted_is_read(self, connector, api, db, checkpoints, noted) -> None:
        """PostgreSQL and ArangoDB took a list with the settings' digest at its end."""
        delta_pages(api, {None: page([draft_file("i1", version=2)], delta_link=delta_url("d1")), "d1": page([], delta_link=delta_url("d1"))})
        serve_item(api, "i1", [])
        library(api, ANY_READER)
        await sync_site(connector, groups_read=True)
        link = checkpoints.values_for(f"{SITE_ID}/{DRIVE_ID}")
        link["owed"] = noted

        await sync_site(connector, groups_read=True)

        assert tokens(api) == [None, "d1", None] and not link["owed"]

    @pytest.mark.parametrize("before", ["readers saw drafts", "no run had looked at the settings"])
    async def test_a_file_refused_for_good_leaves_no_other_with_the_text_of_its_draft(
        self, connector, api, db, checkpoints, monkeypatch, before,
    ) -> None:
        clock = [1_700_000_000_000]
        monkeypatch.setattr(sharepoint_module, "get_epoch_timestamp_in_ms", lambda: clock[0])
        settings_key = f"draft-settings/library/{DRIVE_ID}"

        async def hours(count: int) -> int:
            """How often the library was listed in full in them."""
            earlier = tokens(api).count(None)
            for _ in range(count):
                clock[0] += 3_600_000
                await sync_site(connector, groups_read=True)
            return tokens(api).count(None) - earlier

        for item_id in ("i1", "i2"):
            seed_file(db, connector, item_id, version=3)
            serve_item(api, item_id, [])
            api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/{item_id}/versions/1.0/content",
                   httpx.Response(302, headers={"Location": f"https://download.example/{item_id}/1.0"}))
        delta_pages(api, {None: page([draft_file("i1", version=3), draft_file("i2", version=3)], delta_link=delta_url("d1")),
                          "d1": page([], delta_link=delta_url("d1"))})
        library(api, ANY_READER)
        assert await hours(2) == 1
        if before != "readers saw drafts":
            del checkpoints.sync_points[next(k for k in checkpoints.sync_points if k.endswith(settings_key))]

        library(api, EDITORS_ONLY)
        file_state(api, "i1", EDITORS_ONLY, "1.1", ["1.1", "1.0"])
        state_of_i2 = f"{WEB_REST}/GetFileById('{UID['i2']}')/ListItemAllFields"
        api.on("GET", state_of_i2, graph_error(403, "accessDenied"))
        assert await hours(1) == 1
        assert reindexed(db) == ["i1"]
        assert await connector.get_signed_url(db.records["i1"]) == "https://download.example/i1/1.0"

        # i2 is still owed: the library is listed for it five times in all, then once a day, and no more often for the settings.
        link = checkpoints.values_for(f"{SITE_ID}/{DRIVE_ID}")
        assert (await hours(4), link["owed"][0]) == (4, 5)
        assert (await hours(23), link["owed"][0]) == (0, 5)
        assert DRIVE_ID in connector._health.owed
        assert (await hours(1), link["owed"][0]) == (1, 6)
        assert reindexed(db) == ["i1"]

        file_state(api, "i2", EDITORS_ONLY, "1.1", ["1.1", "1.0"])
        assert await hours(24) == 1
        assert reindexed(db) == ["i1", "i2"] and not link["owed"]
        assert await connector.get_signed_url(db.records["i2"]) == "https://download.example/i2/1.0"


class TestPages:
    async def test_a_page_never_published_is_not_listed(self, connector, api, db) -> None:
        api.on("GET", PAGES, page([site_page("pe1")]))
        delta_pages(api, {None: page([], delta_link=delta_url("d1"))})
        pages_library(api, EDITORS_ONLY)
        page_state(api, EDITORS_ONLY, "0.1", ["0.1"])

        await sync_site(connector)

        assert PAGE_ID not in db.records

    @GONE_FOR_READERS
    async def test_a_stored_page_readers_no_longer_see_is_removed(self, connector, api, db, label, versions) -> None:
        seed_page(db, connector, etag="pe1")
        api.on("GET", PAGES, page([site_page("pe2")]))
        delta_pages(api, {None: page([], delta_link=delta_url("d1"))})
        pages_library(api, EDITORS_ONLY)
        page_state(api, EDITORS_ONLY, label, versions, taken_back=True)

        await sync_site(connector)

        assert PAGE_ID not in db.records

    async def test_pages_of_a_site_that_is_not_at_its_address_wait(self, connector, api, db) -> None:
        seed_page(db, connector, etag="pe1")
        api.on("GET", PAGES, page([site_page("pe2")]))
        api.on("GET", f"{PAGES}/{PAGE_ID}", site_page("pe2"))
        delta_pages(api, {None: page([], delta_link=delta_url("d1"))})
        for path in (SITE_PAGES_REST, f"{WEB_REST}/GetFileById('{PAGE_ID}')/ListItemAllFields"):
            api.on("GET", path, graph_error(404, "-2147024894, System.IO.FileNotFoundException"))

        await sync_site(connector)

        assert db.records[PAGE_ID].external_revision_id == "pe1"
        assert not connector._health.complete, "the run says that it could not read them"

    @pytest.mark.parametrize(("etag", "answers"), [("pe1", False), ("pe2", True), ("pe2", False)],
                             ids=["unchanged", "edited", "edited, and the page is not answered for either"])
    async def test_a_draft_page_stays_when_the_library_s_settings_cannot_be_read(self, connector, api, db, etag, answers) -> None:
        # Readers see drafts here, so the page is stored though it was never published; then the settings are not answered.
        seed_page(db, connector, etag="pe1")
        api.on("GET", PAGES, page([listed_as(site_page(etag), "draft", "0.1")]))
        delta_pages(api, {None: page([], delta_link=delta_url("d1"))})

        def settings_refused(request: httpx.Request) -> httpx.Response:
            if "DraftVersionVisibility" in api.query(request).get("$select", ""):
                return httpx.Response(403)
            return json_response(rest_body({"HasUniqueRoleAssignments": False}))

        api.on("GET", SITE_PAGES_REST, settings_refused)
        state = f"{WEB_REST}/GetFileById('{PAGE_ID}')/ListItemAllFields"
        if answers:
            page_state(api, ANY_READER, "0.1", ["0.1"])
        else:
            api.on("GET", state, httpx.Response(403))

        await sync_site(connector)

        assert db.deleted == []
        assert db.records[PAGE_ID].external_revision_id == ("pe2" if answers else "pe1")
        assert bool(api.calls("GET", state)) is (etag == "pe2"), "only a page that changed is asked for"
        assert connector._health.complete is (answers or etag == "pe1")

    @pytest.mark.parametrize("status", [PENDING, REFUSED], ids=["it waits", "it was refused"])
    async def test_a_page_not_approved_is_not_taken_for_a_published_one(self, connector, api, db, status) -> None:
        # Without minor versions what waits for approval has a major number, and the listing may call it published.
        seed_page(db, connector, etag="pe1")
        api.on("GET", PAGES, page([listed_as(site_page("pe2", title="Office closes in March"), "published", "2.0")]))
        delta_pages(api, {None: page([], delta_link=delta_url("d1")), "d1": page([], delta_link=delta_url("d2"))})
        pages_library(api, APPROVAL_ONLY)
        page_state(api, APPROVAL_ONLY, "2.0", {"2.0": "Office closes in March", "1.0": "Plan"}, status=status)

        await sync_site(connector)
        assert db.records[PAGE_ID].record_name.startswith("Plan - ")
        assert db.records[PAGE_ID].external_revision_id == "pe2 1.0"

        page_state(api, APPROVAL_ONLY, "2.0", ["2.0", "1.0"])  # approved, which leaves its eTag as it was
        await sync_site(connector)
        assert db.records[PAGE_ID].record_name.startswith("Office closes in March - ")

    async def test_a_page_never_approved_is_not_listed(self, connector, api, db) -> None:
        api.on("GET", PAGES, page([listed_as(site_page("pe1"), "published", "1.0")]))
        delta_pages(api, {None: page([], delta_link=delta_url("d1"))})
        pages_library(api, APPROVAL_ONLY)
        page_state(api, APPROVAL_ONLY, "1.0", ["1.0"], status=PENDING)

        await sync_site(connector)

        assert PAGE_ID not in db.records

    async def test_a_reindex_removes_a_page_that_was_refused(self, connector, api, db) -> None:
        seed_page(db, connector, etag="pe1")
        api.on("GET", f"{PAGES}/{PAGE_ID}", listed_as(site_page("pe1"), "published", "1.0"))
        page_state(api, APPROVAL_ONLY, "1.0", ["1.0"], status=REFUSED)

        assert await connector._check_and_fetch_updated_page_record(db.records[PAGE_ID]) == NOT_REINDEXED
        assert PAGE_ID not in db.records

    async def test_pages_are_read_again_when_their_library_shows_drafts_again(self, connector, api, db) -> None:
        seed_page(db, connector, etag="pe1")
        api.on("GET", PAGES, page([site_page("pe1")]))
        delta_pages(api, {None: page([], delta_link=delta_url("d1")), "d1": page([], delta_link=delta_url("d2"))})
        pages_library(api, EDITORS_ONLY)
        page_state(api, EDITORS_ONLY, "1.1", ["1.1", "1.0"])
        await sync_site(connector)
        db.content_updates.clear()

        pages_library(api, ANY_READER)
        await sync_site(connector)

        assert reindexed(db) == [PAGE_ID]

    async def test_pages_are_read_again_when_their_library_starts_hiding_drafts(self, connector, api, db) -> None:
        seed_page(db, connector, etag="pe1")
        api.on("GET", PAGES, page([site_page("pe1")]))
        delta_pages(api, {None: page([], delta_link=delta_url("d1")), "d1": page([], delta_link=delta_url("d2"))})
        pages_library(api, ANY_READER)
        await sync_site(connector)
        assert reindexed(db) == []

        pages_library(api, EDITORS_ONLY)
        page_state(api, EDITORS_ONLY, "1.1", ["1.1", "1.0"])
        await sync_site(connector)

        assert reindexed(db) == [PAGE_ID]

    async def test_a_page_refused_for_good_leaves_no_other_with_the_text_of_its_draft(self, connector, api, db) -> None:
        OTHER = "b1b2c3d4-0000-4000-8000-0000000000bb"
        seed_page(db, connector, etag="pe1")
        first = db.records[PAGE_ID]
        db.seed_record(first.model_copy(update={"id": "rec-other", "external_record_id": OTHER}))
        api.on("GET", PAGES, page([site_page("pe1"), {**site_page("pe1"), "id": OTHER, "name": "Other.aspx"}]))
        delta_pages(api, {None: page([], delta_link=delta_url("d1")), "d1": page([], delta_link=delta_url("d1"))})
        pages_library(api, ANY_READER)
        await sync_site(connector)
        assert reindexed(db) == []

        pages_library(api, EDITORS_ONLY)
        page_state(api, EDITORS_ONLY, "1.1", ["1.1", "1.0"])
        other = f"{WEB_REST}/GetFileById('{OTHER}')/ListItemAllFields"
        api.on("GET", other, graph_error(403, "accessDenied"))
        hidden = DraftState.from_item({"OData__UIVersionString": "1.1", "OData__ModerationStatus": 0, "ParentList": EDITORS_ONLY})
        for _ in range(3):
            await sync_site(connector)
            assert await connector._drafts_as_synced(f"pages/{SITE_ID}", hidden), "a fetch reads the version readers see"
            assert reindexed(db) == [PAGE_ID], "once"
            assert db.records[OTHER].external_revision_id == "pe1", "it stays as it was"
            assert any("draft state of page" in p for p in connector._health.problems)

        item_state(api, OTHER, EDITORS_ONLY, "1.1", ["1.1", "1.0"])
        await sync_site(connector)
        assert reindexed(db) == [PAGE_ID, OTHER]
        assert db.records[OTHER].external_revision_id == "pe1 1.0"

    @pytest.mark.parametrize("stored", [True, False], ids=["stored before the edit", "first seen with the draft"])
    async def test_a_page_with_a_newer_draft_keeps_its_published_title(self, connector, api, db, stored: bool) -> None:
        # Graph lists a page with the title of its current version, which here is a draft.
        if stored:
            seed_page(db, connector, etag="pe1")
        api.on("GET", PAGES, page([site_page("pe2", title="Office closes in March")]))
        delta_pages(api, {None: page([], delta_link=delta_url("d1"))})
        pages_library(api, EDITORS_ONLY)
        page_state(api, EDITORS_ONLY, "1.1", {"1.1": "Office closes in March", "1.0": "Plan"})

        await sync_site(connector)

        assert db.records[PAGE_ID].record_name.startswith("Plan - ")

    async def test_a_published_version_without_a_title_goes_by_the_page_s_file_name(self, connector, api, db) -> None:
        api.on("GET", PAGES, page([site_page("pe2", title="Office closes in March")]))
        delta_pages(api, {None: page([], delta_link=delta_url("d1"))})
        pages_library(api, EDITORS_ONLY)
        page_state(api, EDITORS_ONLY, "1.1", ["1.1", "1.0"])

        await sync_site(connector)

        assert db.records[PAGE_ID].record_name.startswith("Plan.aspx - ")

    async def test_a_published_edit_brings_its_new_title(self, connector, api, db) -> None:
        seed_page(db, connector, etag="pe1")
        api.on("GET", PAGES, page([site_page("pe2", title="Plan for 2025")]))
        delta_pages(api, {None: page([], delta_link=delta_url("d1"))})
        pages_library(api, EDITORS_ONLY)
        page_state(api, EDITORS_ONLY, "2.0", {"2.0": "Plan for 2025", "1.0": "Plan"})

        await sync_site(connector)

        assert db.records[PAGE_ID].record_name.startswith("Plan for 2025 - ")

    async def test_a_reindex_does_not_bring_the_draft_s_title(self, connector, api, db) -> None:
        seed_page(db, connector, etag="pe1")
        api.on("GET", f"{PAGES}/{PAGE_ID}", site_page("pe2", title="Office closes in March"))
        page_state(api, EDITORS_ONLY, "1.1", {"1.1": "Office closes in March", "1.0": "Plan"})

        updated, _ = await connector._check_and_fetch_updated_page_record(db.records[PAGE_ID])

        assert updated.record_name.startswith("Plan - ")

    async def test_a_reindex_removes_a_page_its_readers_no_longer_see(self, connector, api, db) -> None:
        seed_page(db, connector, etag="pe1")
        api.on("GET", f"{PAGES}/{PAGE_ID}", site_page("pe2"))
        page_state(api, EDITORS_ONLY, "0.2", ["0.2", "0.1"])  # taken back to a draft that was never published

        assert await connector._check_and_fetch_updated_page_record(db.records[PAGE_ID]) == NOT_REINDEXED
        assert PAGE_ID not in db.records


async def test_a_full_sync_in_which_nothing_changed_indexes_nothing_again(connector, api, db, checkpoints) -> None:
    seed_file(db, connector, "i1", version=3)
    serve_item(api, "i1", [])
    seed_page(db, connector, etag="pe1")
    api.on("GET", PAGES, page([site_page("pe1")]))
    delta_pages(api, {None: page([draft_file("i1", version=3)], delta_link=delta_url("d1"))})
    library(api, EDITORS_ONLY)
    file_state(api, "i1", EDITORS_ONLY, "1.0", ["1.0"])
    pages_library(api, EDITORS_ONLY)
    page_state(api, EDITORS_ONLY, "1.0", ["1.0"])
    await sync_site(connector)
    assert sorted(reindexed(db)) == [PAGE_ID, "i1"], "the first run reads again what may have been stored from a draft"
    db.content_updates.clear()

    # What a full sync's preparation does: only sync points stored with keepOnFullSync survive.
    for key in [k for k, v in checkpoints.sync_points.items() if not v.get("keepOnFullSync")]:
        del checkpoints.sync_points[key]
    await sync_site(connector)

    assert tokens(api) == [None, None], "the library was listed in full again"
    assert reindexed(db) == []
