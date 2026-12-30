"""SharePoint Online when its sync filters change, over the fake SharePoint of ``test_sharepoint_online_sync_behaviour``
(Eng with i1, i2, i-old and pages pg1, pg2, pg-old; Ops with o1).

The records db models the trash: a delete keeps the record, deleted by the connector, and only a full write restores
it, as the processor does.

- What a filter removed comes back when the filter is widened or cleared.
- A page the date filter leaves out is removed, as a file is.
- A restore of a record that inherits waits for a run that read every part of SharePoint: one that could not read a
  grant or a listing anywhere leaves all of them in the trash, and keeps the delta link before them. A record whose own
  grants were read is restored by any run.
- A Site In entry that names no site holds the filter: it removes nothing and the admin is told once, again when
  the entries not found change. The sites it leaves out that were synced keep syncing, so their access follows
  SharePoint's; a site a filter removed stays removed.
- A site the listing leaves out that Graph still has keeps syncing, so its access follows SharePoint's. Named under
  In, it is found: the filter applies.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiolimiter import AsyncLimiter
from ms_graph_fakes import graph_error, page
from sharepoint_behaviour_fakes import (
    DRIVE_ID,
    LIBRARY_REST,
    ROOT_ITEM_ID,
    SITE_ID,
    SITE_URL,
    SP_HOST,
    delta_path,
    delta_url,
    drive_path,
    drive_payload,
    file_item,
    guid_etag,
    left_out,
    ready_connector,
    rest_results,
    role_assignment,
    root_item,
    route_sharepoint_http,
    serve_item,
    serve_library_permissions,
    serve_site_pages_permissions,
    site_payload,
    sp_group,
    sp_user,
)
from test_sharepoint_online_sync_behaviour import (
    OPS_DRIVE,
    OPS_ID,
    OPS_REST,
    OPS_ROOT,
    OPS_URL,
    PAGES,
    SITE_REST,
    delta_pages,
    rest_users,
    run_full_sync,
    serve_eng_and_ops,
    site_page,
    stored_link,
)

from app.config.constants.arangodb import DeleteSource
from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.core.sync import sync_runner
from app.connectors.sources.microsoft.sharepoint_online.connector import (
    FILTERED_SITES_SYNC_POINT_KEY,
)
from app.connectors.sources.microsoft.sharepoint_online.sync_health import (
    SharePointSyncIncomplete,
)

OPS_RECORDS = {f"{OPS_DRIVE}:root:{OPS_ROOT}", "o1"}
NO_SUCH_SITE = f"{SP_HOST},{'0' * 32},{'0' * 32}"
NOR_THIS_SITE = f"{SP_HOST},{'9' * 32},{'9' * 32}"
JUNE_2024 = int(datetime(2024, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)


@pytest.fixture(autouse=True)
def no_retry_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    # An incomplete full sync leaves the connector id in this module-level set for the rest of the process.
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())


@pytest.fixture
def no_pace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the connector's own requests a second, for a test of several runs."""
    async def at_once(*_: object) -> None:
        return None

    monkeypatch.setattr("app.sources.client.resilience.ResiliencePolicy.acquire", at_once)
    monkeypatch.setattr(AsyncLimiter, "acquire", at_once)


@pytest.fixture(autouse=True)
def fresh_notice_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(BaseConnector, "_notification_cache", {})


@pytest.fixture
def api(cloud: Any, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    route_sharepoint_http(monkeypatch, cloud)
    cloud.on("GET", drive_path(), page([drive_payload()]))
    cloud.on("GET", f"/v1.0/drives/{DRIVE_ID}/root", root_item())
    serve_library_permissions(cloud)
    serve_site_pages_permissions(cloud)
    return cloud


@pytest.fixture
async def connector(api: Any, db: Any, checkpoints: Any) -> Any:  # noqa: ANN401
    return await ready_connector(api, db, checkpoints)


@pytest.fixture
async def synced(connector: Any, api: Any, db: Any) -> Any:  # noqa: ANN401
    serve_eng_and_ops(api)
    db.keep_trash()
    await connector.run_sync()
    assert OPS_RECORDS | {"i1", "i2", "pg1", "pg2"} <= set(db.records)
    return connector


def set_filters(connector: Any, **values: dict[str, Any]) -> None:  # noqa: ANN401
    connector.config_service.config["filters"] = {"sync": {"values": values}}


def ops_library(connector: Any) -> dict[str, Any]:  # noqa: ANN401
    """The library filter's Not in, with the Ops library."""
    url = connector._normalize_document_library_url(drive_payload(OPS_DRIVE, "Ops Docs")["webUrl"])
    return {"operator": "not_in", "value": [url], "type": "multiselect"}


def sites(operator: str, *site_ids: str) -> dict[str, Any]:
    return {"operator": operator, "value": list(site_ids), "type": "multiselect"}


def modified_after(epoch_ms: int) -> dict[str, Any]:
    return {"operator": "is_after", "type": "datetime", "value": {"start": epoch_ms, "end": None}}


def site_notices(connector: Any) -> list[dict[str, Any]]:  # noqa: ANN401
    return [n for n in connector._notification_service.sent if "site filter" in str(n.get("title"))]


def readers(api: Any, rest: str, *users: dict[str, Any]) -> None:  # noqa: ANN401
    api.on("GET", f"{rest}/roleassignments", rest_users(*(role_assignment(u, "Read") for u in users)))


FOLDER_UNIQUE_ID = "5c1e2a3b-0d4f-4e6a-9b8c-7d6e5f4a3b2c"


def folder_item(item_id: str, parent_id: str = ROOT_ITEM_ID, *, etag: str = "fe1") -> dict[str, Any]:
    path = "/drive/root:" if parent_id == ROOT_ITEM_ID else f"/drive/root:/{parent_id}"
    return {"id": item_id, "name": item_id, "eTag": etag, "folder": {"childCount": 1},
            "createdDateTime": "2024-01-01T00:00:00Z", "lastModifiedDateTime": "2024-01-01T00:00:00Z",
            "parentReference": {"driveId": DRIVE_ID, "id": parent_id, "path": path}}


def finance_folder(api: Any, *, readable: bool) -> dict[str, Any]:  # noqa: ANN401
    """Folder f-fin with its own permissions (list item 7), read or refused."""
    serve_library_permissions(api, unique_items=((7, FOLDER_UNIQUE_ID),))
    api.on("GET", f"{LIBRARY_REST}/items(7)/roleassignments",
           rest_results() if readable else graph_error(403, "accessDenied"))
    serve_item(api, "f-fin", [])
    return folder_item("f-fin", etag=guid_etag(FOLDER_UNIQUE_ID))


def in_connector_trash(db: Any, external_id: str) -> None:  # noqa: ANN401
    db.trash[external_id] = db.records.pop(external_id).model_copy(
        update={"is_deleted": True, "delete_source": DeleteSource.CONNECTOR}
    )


def site_readable_by(db: Any, site_id: str, email: str) -> bool:  # noqa: ANN401
    return any(p.email == email for p in db.record_group_permissions[site_id])


def a_folder_grant_unread(api: Any) -> None:  # noqa: ANN401
    delta_pages(api, {None: page([root_item(), finance_folder(api, readable=False)], delta_link=delta_url("d1"))})


def a_site_grant_unread(api: Any) -> None:  # noqa: ANN401
    api.on("GET", f"{SITE_REST}/roleassignments", graph_error(403, "accessDenied"))


def a_delta_page_unread(api: Any) -> None:  # noqa: ANN401
    delta_pages(api, {None: graph_error(403, "accessDenied")})


def the_page_listing_unread(api: Any) -> None:  # noqa: ANN401
    api.on("GET", PAGES, graph_error(403, "accessDenied"))


SECRET_UNIQUE_ID = "7a2b3c4d-5e6f-4a1b-8c2d-3e4f5a6b7c8d"


def a_child_grant_unread(api: Any) -> None:  # noqa: ANN401
    """Under f-sub, a second file with its own permissions (list item 8), which are refused."""
    serve_library_permissions(api, unique_items=((8, SECRET_UNIQUE_ID),))
    api.on("GET", f"{LIBRARY_REST}/items(8)/roleassignments", graph_error(403, "accessDenied"))
    secret = file_item("i-secret", "secret.pdf", etag=guid_etag(SECRET_UNIQUE_ID), parent_id="f-sub",
                       path="/drive/root:/f-sub")
    serve_item(api, "i-secret", [])
    filed = file_item("i-sub", "q4.pdf", parent_id="f-sub", path="/drive/root:/f-sub")
    api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/f-sub/children", page([filed, secret]))


def the_children_unlisted(api: Any) -> None:  # noqa: ANN401
    api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/f-sub/children", graph_error(403, "accessDenied"))


class TestPagesUnderTheLibraryFilter:
    @pytest.mark.parametrize(("library", "operator", "kept"), [
        ("Ops Docs", "in", False), ("Ops Docs", "not_in", True), ("SitePages", "in", True), ("SitePages", "not_in", False),
    ])
    async def test_a_page_is_judged_as_its_site_pages_library(
        self, synced: Any, db: Any, checkpoints: Any, library: str, operator: str, kept: bool,  # noqa: ANN401
    ) -> None:
        url = synced._normalize_document_library_url(f"{SITE_URL}/{library}")
        set_filters(synced, drive_ids={"operator": operator, "value": [url], "type": "multiselect"})

        await run_full_sync(synced, db, checkpoints)

        assert ({"pg1", "pg2"} <= set(db.records)) is kept

    @pytest.mark.parametrize(("operator", "kept"), [("in", True), ("not_in", False)])
    async def test_a_site_named_sitepages_is_judged_by_its_own_site_pages_library(
        self, synced: Any, operator: str, kept: bool,  # noqa: ANN401
    ) -> None:
        site = f"https://{SP_HOST}/sites/sitepages"
        library = synced._normalize_document_library_url(f"{site}/SitePages")
        assert library == f"{SP_HOST}/sites/sitepages/sitepages"
        synced.sync_filters = FilterCollection.from_dict(
            {"drive_ids": {"operator": operator, "value": [library], "type": "multiselect"}}
        )

        assert synced._page_in_chosen_place(SimpleNamespace(web_url=f"{site}/SitePages/home.aspx")) is kept

    @pytest.mark.parametrize(("operator", "kept"), [("in", True), ("not_in", False)])
    async def test_a_page_in_a_folder_named_sitepages_is_judged_by_its_site_pages_library(
        self, synced: Any, operator: str, kept: bool,  # noqa: ANN401
    ) -> None:
        library = synced._normalize_document_library_url(f"{SITE_URL}/SitePages")
        synced.sync_filters = FilterCollection.from_dict(
            {"drive_ids": {"operator": operator, "value": [library], "type": "multiselect"}}
        )

        assert synced._page_in_chosen_place(SimpleNamespace(web_url=f"{SITE_URL}/SitePages/SitePages/home.aspx")) is kept

    async def test_a_subsite_named_sitepages_is_judged_by_its_own_library_where_the_site_is_known(
        self, synced: Any,  # noqa: ANN401
    ) -> None:
        subsite = f"{SITE_URL}/sitepages"
        library = synced._normalize_document_library_url(f"{subsite}/SitePages")
        synced.sync_filters = FilterCollection.from_dict(
            {"drive_ids": {"operator": "in", "value": [library], "type": "multiselect"}}
        )

        assert synced._page_in_chosen_place(SimpleNamespace(web_url=f"{subsite}/SitePages/home.aspx"), subsite)


class TestWhatAFilterRemovedComesBack:
    async def test_a_library_excluded_then_included_again_is_restored(
        self, synced: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filters(synced, drive_ids=ops_library(synced))
        await run_full_sync(synced, db, checkpoints)
        assert not OPS_RECORDS & set(db.records)
        assert OPS_RECORDS <= set(db.trash)

        set_filters(synced)
        await run_full_sync(synced, db, checkpoints)

        assert OPS_RECORDS <= set(db.records)
        assert not OPS_RECORDS & set(db.trash)

    async def test_a_restore_replaces_the_grants_and_any_other_write_adds(
        self, synced: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filters(synced, drive_ids=ops_library(synced))
        await run_full_sync(synced, db, checkpoints)
        set_filters(synced)
        writes = len(db.record_batches)

        await run_full_sync(synced, db, checkpoints)

        written = {r.external_record_id: r for batch in db.record_batches[writes:] for r in batch}
        # A grant revoked at the source while it was in the trash must not outlive the restore, on any run.
        assert all(written[external_id].rewrite_permissions for external_id in OPS_RECORDS)
        assert not any(r.rewrite_permissions for external_id, r in written.items() if external_id not in OPS_RECORDS)

    async def test_pages_left_out_by_a_date_filter_are_removed_and_restored_when_it_is_cleared(
        self, synced: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filters(synced, modified=modified_after(JUNE_2024))
        await run_full_sync(synced, db, checkpoints)
        assert not {"pg1", "pg2"} & set(db.records)

        set_filters(synced)
        await run_full_sync(synced, db, checkpoints)

        assert {"pg1", "pg2"} <= set(db.records)

    async def test_a_page_the_date_filter_still_includes_stays(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        recent = {**site_page("pg1", "Home"), "lastModifiedDateTime": "2024-07-01T10:00:00Z"}
        api.on("GET", PAGES, page([recent, site_page("pg2", "News"), site_page("pg-old", "Old")]))
        set_filters(synced, modified=modified_after(JUNE_2024))

        await run_full_sync(synced, db, checkpoints)

        assert "pg1" in db.records
        assert not {"pg2", "pg-old"} & set(db.records)

    async def test_a_restore_wins_over_a_metadata_change(
        self, synced: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filters(synced, drive_ids=ops_library(synced))
        await run_full_sync(synced, db, checkpoints)
        set_filters(synced)

        class NewLabel:
            def skip(self, drive_id: str, item_id: str) -> None:
                return None

            def new_sync(self) -> None:
                return None

            async def fields_for(
                self, drive_id: str, item_id: str, held: Any,  # noqa: ANN401
                *, changed: bool, version: str | None = None, revision: str | None = None,
            ) -> Any:  # noqa: ANN401
                return {"label": "Confidential"}

        synced._item_metadata = NewLabel()
        await run_full_sync(synced, db, checkpoints)

        assert OPS_RECORDS <= set(db.records)
        assert not OPS_RECORDS & set(db.trash)

    @pytest.mark.parametrize(
        "failure", [a_folder_grant_unread, a_site_grant_unread, a_delta_page_unread, the_page_listing_unread],
    )
    async def test_a_part_not_read_in_one_site_keeps_no_restore_of_another_in_the_trash(
        self, synced: Any, api: Any, db: Any, checkpoints: Any, failure: Any,  # noqa: ANN401
    ) -> None:
        set_filters(synced, drive_ids=ops_library(synced))
        await run_full_sync(synced, db, checkpoints)
        set_filters(synced)
        # In Eng: the Ops library's records inherit nothing from it.
        failure(api)

        await run_full_sync(synced, db, checkpoints)

        assert OPS_RECORDS <= set(db.records)
        assert not OPS_RECORDS & set(db.trash)
        assert synced.full_sync_coverage().read_failed is True, "and the run is no success"

    async def test_a_clean_run_restores_a_file_that_inherits(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        in_connector_trash(db, "i1")

        await run_full_sync(synced, db, checkpoints)

        assert "i1" in db.records and "i1" not in db.trash
        assert db.records["i1"].inherit_permissions is True

    async def test_a_record_with_its_own_grants_read_is_restored_by_a_run_that_did_not_read_those_of_its_site(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        folder = finance_folder(api, readable=True)
        filed = file_item("i-fin", "q3.pdf", parent_id="f-fin", path="/drive/root:/f-fin")
        serve_item(api, "i-fin", [])
        delta_pages(api, {None: page([root_item(), folder, filed], delta_link=delta_url("d1"))})
        await run_full_sync(synced, db, checkpoints)
        in_connector_trash(db, "f-fin")
        in_connector_trash(db, "i-fin")
        a_site_grant_unread(api)

        await run_full_sync(synced, db, checkpoints)

        assert "f-fin" in db.records and "f-fin" not in db.trash
        assert db.records["f-fin"].inherit_permissions is False
        assert "i-fin" in db.trash and "i-fin" not in db.records

    async def test_a_page_restore_waits_for_a_run_that_reads_the_site_grants_it_inherits(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filters(synced, modified=modified_after(JUNE_2024))
        await run_full_sync(synced, db, checkpoints)
        set_filters(synced)
        api.on("GET", f"{SITE_REST}/roleassignments", graph_error(403, "accessDenied"))

        await run_full_sync(synced, db, checkpoints)
        assert {"pg1", "pg2"} <= set(db.trash)

        readers(api, SITE_REST, sp_user(11, "ana@contoso.com"))
        await run_full_sync(synced, db, checkpoints)
        assert {"pg1", "pg2"} <= set(db.records)

    async def test_a_file_listed_before_a_folder_whose_grants_are_refused_stays_in_the_trash(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        folder = finance_folder(api, readable=True)
        filed = file_item("i-fin", "q3.pdf", parent_id="f-fin", path="/drive/root:/f-fin")
        serve_item(api, "i-fin", [])
        delta_pages(api, {None: page([root_item(), folder, filed], delta_link=delta_url("d1"))})
        await run_full_sync(synced, db, checkpoints)
        in_connector_trash(db, "i-fin")
        finance_folder(api, readable=False)
        # Delta lists a folder after what is in it.
        delta_pages(api, {None: page([root_item(), filed, folder], delta_link=delta_url("d1"))})

        await run_full_sync(synced, db, checkpoints)
        assert "i-fin" in db.trash and "i-fin" not in db.records

        finance_folder(api, readable=True)
        await run_full_sync(synced, db, checkpoints)
        assert "i-fin" in db.records

    async def test_the_delta_link_waits_with_a_restore_and_moves_on_with_it(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        grandparent = finance_folder(api, readable=True)
        parent = folder_item("f-sub", "f-fin")
        filed = file_item("i-sub", "q4.pdf", parent_id="f-sub", path="/drive/root:/f-fin/f-sub")
        serve_item(api, "f-sub", [])
        serve_item(api, "i-sub", [])
        delta_pages(api, {None: page([root_item(), grandparent, parent, filed], delta_link=delta_url("d1"))})
        await run_full_sync(synced, db, checkpoints)
        in_connector_trash(db, "i-sub")
        finance_folder(api, readable=False)
        # An incremental run: the grandparent changed, the parent did not.
        delta_pages(api, {"d1": page([grandparent, {**filed, "eTag": "e2"}], delta_link=delta_url("d2"))})
        api.on("GET", delta_path(OPS_DRIVE), page([], delta_link=delta_url("o2", OPS_DRIVE)))

        with left_out(synced, "permissions in library"):
            await synced.run_sync()

        assert "i-sub" in db.trash and "i-sub" not in db.records
        assert stored_link(checkpoints)["deltaLink"] == delta_url("d1"), "the next run reads the file again"

        finance_folder(api, readable=True)
        await synced.run_sync()

        assert "i-sub" in db.records and "i-sub" not in db.trash
        assert stored_link(checkpoints)["deltaLink"] == delta_url("d2")

    async def test_a_folder_moved_under_one_whose_grants_are_refused_stays_in_the_trash_with_its_file(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        moved_to = finance_folder(api, readable=True)
        folder = folder_item("f-sub")
        filed = file_item("i-sub", "q4.pdf", parent_id="f-sub", path="/drive/root:/f-sub")
        serve_item(api, "f-sub", [])
        serve_item(api, "i-sub", [])
        delta_pages(api, {None: page([root_item(), moved_to, folder, filed], delta_link=delta_url("d1"))})
        await run_full_sync(synced, db, checkpoints)
        in_connector_trash(db, "f-sub")
        in_connector_trash(db, "i-sub")
        finance_folder(api, readable=False)
        # The folder moved under f-fin, whose grants cannot be read; delta lists it after the file, before f-fin.
        delta_pages(api, {None: page([root_item(), filed, folder_item("f-sub", "f-fin"), moved_to],
                                     delta_link=delta_url("d1"))})

        await run_full_sync(synced, db, checkpoints)

        assert {"f-sub", "i-sub"} <= set(db.trash)
        assert not {"f-sub", "i-sub"} & set(db.records)

    async def test_a_restore_a_folder_listing_writes_waits_for_a_folder_above_listed_later(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        grandparent = finance_folder(api, readable=True)
        parent = folder_item("f-sub", "f-fin")
        filed = file_item("i-sub", "q4.pdf", parent_id="f-sub", path="/drive/root:/f-fin/f-sub")
        excluded = folder_item("f-other")
        for item in (parent, filed, excluded):
            serve_item(api, item["id"], [])
            api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/{item['id']}", item)
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/f-sub/children", page([filed]))
        delta_pages(api, {None: page([root_item(), grandparent, parent, filed, excluded], delta_link=delta_url("d1"))})
        # Any folder filter: a folder written as new is listed, to write what delta does not report under it.
        set_filters(synced, folder_ids={"operator": "not_in", "type": "list", "value": ["f-other"]})
        await run_full_sync(synced, db, checkpoints)
        in_connector_trash(db, "f-sub")
        in_connector_trash(db, "i-sub")
        finance_folder(api, readable=False)
        delta_pages(api, {"d1": page([{**parent, "eTag": "fe2"}, grandparent], delta_link=delta_url("d2"))})
        api.on("GET", delta_path(OPS_DRIVE), page([], delta_link=delta_url("o2", OPS_DRIVE)))

        with left_out(synced, "permissions in library"):
            await synced.run_sync()

        assert {"f-sub", "i-sub"} <= set(db.trash)
        assert not {"f-sub", "i-sub"} & set(db.records)

    @pytest.mark.parametrize(("failure", "back"), [(a_child_grant_unread, True), (the_children_unlisted, False)])
    async def test_a_restored_folder_waits_when_it_cannot_be_listed_and_not_for_one_file_in_it(
        self, synced: Any, api: Any, db: Any, checkpoints: Any, failure: Any, back: bool,  # noqa: ANN401
    ) -> None:
        parent = folder_item("f-sub")
        filed = file_item("i-sub", "q4.pdf", parent_id="f-sub", path="/drive/root:/f-sub")
        excluded = folder_item("f-other")
        for item in (parent, filed, excluded):
            serve_item(api, item["id"], [])
            api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/{item['id']}", item)
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/f-sub/children", page([filed]))
        delta_pages(api, {None: page([root_item(), parent, filed, excluded], delta_link=delta_url("d1"))})
        set_filters(synced, folder_ids={"operator": "not_in", "type": "list", "value": ["f-other"]})
        await run_full_sync(synced, db, checkpoints)
        in_connector_trash(db, "f-sub")
        in_connector_trash(db, "i-sub")
        failure(api)
        # The folder's own grants are read; what is under it is listed, as it is written as new.
        delta_pages(api, {"d1": page([{**parent, "eTag": "fe2"}], delta_link=delta_url("d2"))})
        api.on("GET", delta_path(OPS_DRIVE), page([], delta_link=delta_url("o2", OPS_DRIVE)))

        with left_out(synced):
            await synced.run_sync()

        assert {"f-sub", "i-sub"} <= set(db.records if back else db.trash)
        assert "i-secret" not in db.records
        assert stored_link(checkpoints).get("deltaLink") != delta_url("d2"), "the next run looks into it again"

    async def test_a_record_a_user_deleted_stays_in_the_trash(self, synced: Any, db: Any, checkpoints: Any) -> None:  # noqa: ANN401
        record = db.records.pop("i2")
        db.trash["i2"] = record.model_copy(update={"is_deleted": True, "delete_source": DeleteSource.USER})

        await run_full_sync(synced, db, checkpoints)

        assert "i2" not in db.records and "i2" in db.trash


class TestASiteFilterEntryThatNamesNoSite:
    async def test_it_removes_nothing_and_tells_the_admin_once(self, synced: Any, db: Any, checkpoints: Any) -> None:  # noqa: ANN401
        before = set(db.records)
        set_filters(synced, site_ids=sites("in", NO_SUCH_SITE))

        unlinked = await run_full_sync(synced, db, checkpoints)
        await run_full_sync(synced, db, checkpoints)

        assert set(db.records) == before
        assert unlinked == set()
        [notice] = site_notices(synced)
        assert f"entry 1 ({NO_SUCH_SITE}) is not a site SharePoint has" in notice["message"]

    async def test_with_one_entry_not_found_the_sites_found_are_not_applied_either(
        self, synced: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filters(synced, site_ids=sites("in", SITE_ID, NO_SUCH_SITE))

        await run_full_sync(synced, db, checkpoints)

        assert OPS_RECORDS <= set(db.records)
        [notice] = site_notices(synced)
        assert "entry 2" in notice["message"]

    async def test_a_reader_removed_from_a_held_site_loses_it(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        readers(api, OPS_REST, sp_user(11, "ana@contoso.com"), sp_user(12, "bo@contoso.com"))
        await run_full_sync(synced, db, checkpoints)
        assert site_readable_by(db, OPS_ID, "bo@contoso.com")
        set_filters(synced, site_ids=sites("in", SITE_ID, NO_SUCH_SITE))
        readers(api, OPS_REST, sp_user(11, "ana@contoso.com"))

        await run_full_sync(synced, db, checkpoints)

        assert OPS_RECORDS <= set(db.records)
        assert site_readable_by(db, OPS_ID, "ana@contoso.com") and not site_readable_by(db, OPS_ID, "bo@contoso.com")

    async def test_a_member_removed_from_a_group_of_a_held_site_loses_it(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filters(synced, site_ids=sites("in", SITE_ID, NO_SUCH_SITE))
        api.on("GET", f"{OPS_REST}/sitegroups", rest_users(sp_group(6, "Ops Members")))
        api.on("GET", f"{OPS_REST}/sitegroups/GetById(6)/users", rest_users(sp_user(12, "bo@contoso.com")))

        await run_full_sync(synced, db, checkpoints)

        [ops_members] = [members for group_id, members in db.user_groups.items() if group_id.startswith(f"{OPS_ID}-")]
        assert ops_members == ["bo@contoso.com"]

    async def test_a_site_a_filter_removed_stays_in_the_trash_while_held(
        self, synced: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        db.keep_trashed_groups = True
        set_filters(synced, site_ids=sites("in", SITE_ID))
        await run_full_sync(synced, db, checkpoints)
        assert db.record_groups[OPS_ID].is_deleted_at_source
        assert OPS_RECORDS <= set(db.trash)

        set_filters(synced, site_ids=sites("in", SITE_ID, NO_SUCH_SITE))
        await run_full_sync(synced, db, checkpoints)

        assert OPS_RECORDS <= set(db.trash)
        assert not OPS_RECORDS & set(db.records)

    async def test_a_site_kept_only_for_its_trash_is_restored_when_included_again(
        self, synced: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        db.keep_trashed_groups = True
        set_filters(synced, site_ids=sites("in", SITE_ID))
        await run_full_sync(synced, db, checkpoints)

        set_filters(synced, site_ids=sites("in", SITE_ID, OPS_ID, NO_SUCH_SITE))
        await run_full_sync(synced, db, checkpoints)

        assert OPS_RECORDS <= set(db.records)
        assert not db.record_groups[OPS_ID].is_deleted_at_source

    async def test_a_full_sync_that_does_not_list_a_removed_site_still_remembers_its_removal(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filters(synced, site_ids=sites("in", SITE_ID))
        await run_full_sync(synced, db, checkpoints)
        api.on("GET", "/v1.0/sites", page([]))
        api.on("GET", f"/v1.0/sites/{OPS_ID}", graph_error(403, "accessDenied"))

        await run_full_sync(synced, db, checkpoints)

        assert OPS_ID in checkpoints.values_for(FILTERED_SITES_SYNC_POINT_KEY)["ids"]

    async def test_a_site_never_synced_is_not_added_while_held(
        self, connector: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        serve_eng_and_ops(api)
        set_filters(connector, site_ids=sites("in", SITE_ID, NO_SUCH_SITE))

        await run_full_sync(connector, db, checkpoints)

        assert OPS_ID not in db.record_groups
        assert not OPS_RECORDS & set(db.records)

    async def test_once_fixed_the_filter_applies(self, synced: Any, db: Any, checkpoints: Any) -> None:  # noqa: ANN401
        set_filters(synced, site_ids=sites("in", NO_SUCH_SITE))
        await run_full_sync(synced, db, checkpoints)

        set_filters(synced, site_ids=sites("in", SITE_ID))
        await run_full_sync(synced, db, checkpoints)

        assert OPS_ID not in db.record_groups
        assert {"i1", "i2"} <= set(db.records)

    async def test_an_excluded_site_that_does_not_exist_removes_nothing_and_is_not_told(
        self, synced: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        before = set(db.records)
        set_filters(synced, site_ids=sites("not_in", NO_SUCH_SITE))

        await run_full_sync(synced, db, checkpoints)

        assert set(db.records) == before
        assert site_notices(synced) == []

    async def test_a_site_listed_no_more_that_graph_still_has_is_kept_while_the_filter_holds(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        api.on("GET", "/v1.0/sites", page([]))
        api.on("GET", f"/v1.0/sites/{OPS_ID}", graph_error(403, "accessDenied"))
        set_filters(synced, site_ids=sites("in", SITE_ID, NO_SUCH_SITE))

        unlinked = await run_full_sync(synced, db, checkpoints)

        assert unlinked == set()

    async def test_a_site_removed_then_included_while_held_is_removed_again_by_a_later_exclusion(
        self, synced: Any, api: Any, db: Any,  # noqa: ANN401
    ) -> None:
        delta_pages(api, {"d1": page([], delta_link=delta_url("d1"))})
        set_filters(synced, site_ids=sites("in", SITE_ID))
        await synced.run_sync()
        assert OPS_ID not in db.record_groups

        set_filters(synced, site_ids=sites("in", SITE_ID, OPS_ID, NO_SUCH_SITE))
        await synced.run_sync()
        assert OPS_ID in db.record_groups

        set_filters(synced, site_ids=sites("in", SITE_ID))
        await synced.run_sync()

        assert OPS_ID not in db.record_groups

    @pytest.mark.parametrize("between", [{}, {"site_ids": sites("not_in", NO_SUCH_SITE)}], ids=["cleared", "not_in"])
    async def test_an_entry_told_is_told_again_after_the_filter_left_in(
        self, synced: Any, db: Any, checkpoints: Any, between: dict[str, Any],  # noqa: ANN401
    ) -> None:
        set_filters(synced, site_ids=sites("in", NO_SUCH_SITE))
        await run_full_sync(synced, db, checkpoints)
        set_filters(synced, **between)
        await run_full_sync(synced, db, checkpoints)
        assert len(site_notices(synced)) == 1

        set_filters(synced, site_ids=sites("in", NO_SUCH_SITE))
        await run_full_sync(synced, db, checkpoints)

        assert len(site_notices(synced)) == 2

    async def test_each_change_of_the_entries_not_found_is_told_even_back_to_one_told_before(
        self, synced: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        for missing in (NO_SUCH_SITE, NOR_THIS_SITE, NO_SUCH_SITE):
            set_filters(synced, site_ids=sites("in", missing))
            await run_full_sync(synced, db, checkpoints)

        assert [missing in n["message"] for n in site_notices(synced)] == [True, False, True]


class TestASiteTheListingLeavesOutThatGraphStillHas:
    async def test_a_reader_removed_from_it_loses_it(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        readers(api, OPS_REST, sp_user(11, "ana@contoso.com"), sp_user(12, "bo@contoso.com"))
        await run_full_sync(synced, db, checkpoints)
        assert site_readable_by(db, OPS_ID, "bo@contoso.com")
        api.on("GET", "/v1.0/sites", page([]))
        readers(api, OPS_REST, sp_user(11, "ana@contoso.com"))

        await run_full_sync(synced, db, checkpoints)

        assert OPS_RECORDS <= set(db.records)
        assert site_readable_by(db, OPS_ID, "ana@contoso.com") and not site_readable_by(db, OPS_ID, "bo@contoso.com")

    async def test_an_in_entry_it_names_is_found_and_the_filter_applies(
        self, synced: Any, api: Any, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        # Ops is left out of the listing, and Graph still reads it; Eng, the root site, is listed.
        api.on("GET", "/v1.0/sites", page([]))
        set_filters(synced, site_ids=sites("in", OPS_ID))

        await run_full_sync(synced, db, checkpoints)

        assert OPS_RECORDS <= set(db.records)
        assert not {"i1", "i2", "pg1", "pg2"} & set(db.records)
        assert site_notices(synced) == []


def ops_site_gone(connector: Any, api: Any) -> None:  # noqa: ANN401
    api.on("GET", "/v1.0/sites", page([]))
    api.on("GET", f"/v1.0/sites/{OPS_ID}", graph_error(404, "itemNotFound"))


def ops_library_gone(connector: Any, api: Any) -> None:  # noqa: ANN401
    api.on("GET", drive_path(OPS_ID), page([]))
    api.on("GET", f"/v1.0/drives/{OPS_DRIVE}", graph_error(404, "itemNotFound"))


def ops_site_excluded(connector: Any, api: Any) -> None:  # noqa: ANN401
    set_filters(connector, site_ids=sites("not_in", OPS_ID))


def ops_library_excluded(connector: Any, api: Any) -> None:  # noqa: ANN401
    set_filters(connector, drive_ids=ops_library(connector))


def ops_is_back(connector: Any, api: Any) -> None:  # noqa: ANN401
    """The site and its library are there again, restored or let in by the filters."""
    set_filters(connector)
    ops = site_payload(OPS_ID, OPS_URL, "ops")
    api.on("GET", "/v1.0/sites", page([ops]))
    api.on("GET", f"/v1.0/sites/{OPS_ID}", ops)
    api.on("GET", drive_path(OPS_ID), page([drive_payload(OPS_DRIVE, "Ops Docs")]))
    serve_library_permissions(api, drive_id=OPS_DRIVE)


@pytest.mark.usefixtures("no_pace")
class TestARemovalTheStoreDoesNotFinish:
    """A site or library that is gone, or that a filter now excludes, stays readable until all of it is removed."""

    @pytest.fixture
    async def quiet(self, synced: Any, api: Any) -> Any:  # noqa: ANN401
        """Both sites synced, and nothing changed in the Eng library since."""
        api.on("GET", delta_path(OPS_DRIVE), page([], delta_link=delta_url("o1", OPS_DRIVE)))
        delta_pages(api, {None: page([root_item(), file_item("i1", "plan.docx")], delta_link=delta_url("d1")),
                          "d1": page([], delta_link=delta_url("d1"))})
        return synced

    @pytest.mark.parametrize("change", [ops_site_gone, ops_library_gone, ops_site_excluded, ops_library_excluded])
    @pytest.mark.parametrize("failure", ["answers-false", "raises"])
    async def test_the_next_run_finishes_it_and_this_one_says_it_did_not(
        self, quiet: Any, api: Any, db: Any, monkeypatch: pytest.MonkeyPatch, change: Any, failure: str,  # noqa: ANN401
    ) -> None:
        change(quiet, api)
        remove, asked = db.on_record_group_deleted, []

        async def out_of_memory_once(external_group_id: str, connector_id: str) -> bool:
            asked.append(external_group_id)
            if len(asked) > 1:
                return await remove(external_group_id, connector_id)
            if failure == "raises":
                raise RuntimeError("the store took too long")
            return False

        monkeypatch.setattr(db, "on_record_group_deleted", out_of_memory_once)
        api.on("GET", PAGES, page([site_page("pg9", "New")]))

        with pytest.raises(SharePointSyncIncomplete, match="removal of"):
            await quiet.run_sync()
        assert "o1" in db.records
        assert "pg9" in db.records, "the other site is synced all the same"

        await quiet.run_sync()
        assert "o1" not in db.records
        assert len(asked) == 2 and len(set(asked)) == 1

        await quiet.run_sync()
        assert len(asked) == 2, "once it is removed, it is not asked for again"

    @pytest.mark.parametrize("change", [ops_site_gone, ops_library_gone, ops_site_excluded, ops_library_excluded])
    @pytest.mark.parametrize("failure", ["answers-false", "raises"])
    async def test_a_full_sync_still_ends_with_the_sweep_that_takes_the_access_away(
        self, quiet: Any, api: Any, db: Any, checkpoints: Any, monkeypatch: pytest.MonkeyPatch, change: Any,  # noqa: ANN401
        failure: str,
    ) -> None:
        """A run that counts as unfinished has no sweep: the content would stay readable for as long as the store refuses."""
        change(quiet, api)
        monkeypatch.setattr(db, "on_record_group_deleted", AsyncMock(
            return_value=False, side_effect=RuntimeError("the store took too long") if failure == "raises" else None))

        for _ in range(2):
            taken_away = await run_full_sync(quiet, db, checkpoints)

            assert "o1" in db.records
            assert "records/o1" in taken_away
            assert "records/i1" not in taken_away

    @pytest.mark.parametrize("change", [ops_site_gone, ops_library_gone, ops_site_excluded, ops_library_excluded])
    async def test_one_that_fails_once_in_a_full_sync_is_finished_in_it(
        self, quiet: Any, api: Any, db: Any, checkpoints: Any, monkeypatch: pytest.MonkeyPatch, change: Any,  # noqa: ANN401
    ) -> None:
        """The sweep would only unlink what is left: stored for good, as no later removal finds it."""
        change(quiet, api)
        remove, answers = db.on_record_group_deleted, iter([False])

        async def fails_once(external_group_id: str, connector_id: str) -> bool:
            return next(answers, None) is None and await remove(external_group_id, connector_id)

        monkeypatch.setattr(db, "on_record_group_deleted", fails_once)

        await run_full_sync(quiet, db, checkpoints)

        assert "o1" not in db.records
        assert "i1" in db.records

    @pytest.mark.parametrize("change", [ops_site_gone, ops_library_gone, ops_site_excluded, ops_library_excluded])
    async def test_the_run_after_a_full_sync_without_that_sweep_finishes_it(
        self, quiet: Any, api: Any, db: Any, checkpoints: Any, monkeypatch: pytest.MonkeyPatch, change: Any,  # noqa: ANN401
    ) -> None:
        """Something that may concern every site could not be read, so nothing is swept: what the removal left is still readable."""
        change(quiet, api)
        groups = next(answer for _, path, answer in api._routes if path == "/v1.0/groups")
        api.on("GET", "/v1.0/groups", graph_error(500, "generalException"))
        with monkeypatch.context() as patched:
            patched.setattr(db, "on_record_group_deleted", AsyncMock(return_value=False))
            assert "records/o1" not in await run_full_sync(quiet, db, checkpoints)
        assert "o1" in db.records

        api.on("GET", "/v1.0/groups", groups)
        await quiet.run_sync()

        assert "o1" not in db.records

    @pytest.mark.parametrize("change", [ops_site_gone, ops_library_gone, ops_site_excluded, ops_library_excluded])
    async def test_one_that_is_back_before_that_comes_back_whole(
        self, quiet: Any, api: Any, db: Any, monkeypatch: pytest.MonkeyPatch, change: Any,  # noqa: ANN401
    ) -> None:
        """The removal broke off half-way: a part of it is in the trash, and the old change link knows nothing of that."""
        async def breaks_off(_: str, __: str) -> bool:
            db._remove("o1")
            raise RuntimeError("the store took too long")

        change(quiet, api)
        with monkeypatch.context() as patched:
            patched.setattr(db, "on_record_group_deleted", breaks_off)
            with pytest.raises(SharePointSyncIncomplete, match="removal of"):
                await quiet.run_sync()
        assert "o1" not in db.records

        ops_is_back(quiet, api)
        await quiet.run_sync()

        assert OPS_RECORDS <= set(db.records)

    @pytest.mark.parametrize("finished", [False, True])
    @pytest.mark.parametrize("change", [ops_site_gone, ops_site_excluded])
    async def test_a_library_that_does_not_come_back_with_its_site_goes(
        self, quiet: Any, api: Any, db: Any, monkeypatch: pytest.MonkeyPatch, change: Any, finished: bool,  # noqa: ANN401
    ) -> None:
        """It was deleted while the site was away. What a removal that did not finish left of it is still readable."""
        remove = db.on_record_group_deleted

        async def answers(external_group_id: str, connector_id: str) -> bool:
            return finished and external_group_id in db.record_groups and await remove(external_group_id, connector_id)

        change(quiet, api)
        with monkeypatch.context() as patched:
            patched.setattr(db, "on_record_group_deleted", answers)
            if finished:
                await quiet.run_sync()
            else:
                with pytest.raises(SharePointSyncIncomplete, match="removal of"):
                    await quiet.run_sync()
        assert ("o1" in db.records) is not finished

        ops_is_back(quiet, api)
        ops_library_gone(quiet, api)
        asked = len(api.calls("GET", f"/v1.0/drives/{OPS_DRIVE}"))
        await quiet.run_sync()
        await quiet.run_sync()

        assert "o1" not in db.records
        assert len(api.calls("GET", f"/v1.0/drives/{OPS_DRIVE}")) <= asked + 1, "asked for once, not in every run"
