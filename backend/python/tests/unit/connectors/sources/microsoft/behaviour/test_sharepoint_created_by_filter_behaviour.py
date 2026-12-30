"""SharePoint Online's Created by filter (``created_by``, In and Not in), driven over fake Microsoft 365 services.

The connector, the Graph SDK and the shared folder-ID scope are real. Graph and SharePoint REST are answered by the
stub; the records, the sync points and the key-value store are in-memory fakes. The library holds:

    root
    ├── Docs/      (d, by Bob)   ana.pdf (a1, by Ana), bob.pdf (b1, by Bob), ana-id.pdf (a3, by Ana's id only)
    ├── Excluded/  (x, by Ana)   x1.pdf (x1, by Ana)
    ├── app.pdf    (s1, by an app)     sys.pdf (s2, by System Account)     none.pdf (n1, no createdBy)

The tenant lists two users, Ana (whose sign-in name is not her mail) and Bob.
"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from ms_graph_fakes import GRAPH, graph_error, json_response, page
from sharepoint_behaviour_fakes import (
    CONNECTOR_ID,
    CREATED,
    DRIVE_ID,
    MODIFIED,
    ROOT_ITEM_ID,
    SITE_ID,
    SITE_URL,
    deleted_item,
    delta_path,
    delta_url,
    drive_path,
    drive_payload,
    file_item,
    left_out,
    ready_connector,
    root_item,
    route_sharepoint_http,
    serve_library_permissions,
    serve_site_pages_permissions,
    site_payload,
)

from app.config.constants.arangodb import ProgressStatus
from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterSettingsUnavailableError,
)
from app.connectors.sources.microsoft.sharepoint_online.connector import (
    SharePointConnector,
)
from app.connectors.sources.microsoft.sharepoint_online.created_by_scope import (
    CreatedByScope,
)
from app.connectors.sources.microsoft.sharepoint_online.drive_reconciler import Unlisted
from app.connectors.sources.microsoft.sharepoint_online.sync_health import (
    SharePointSyncIncomplete,
)
from tests.unit.connectors.core.folder_id_world import reindex_service, serve_batches

if TYPE_CHECKING:
    import httpx

ROOT = ROOT_ITEM_ID
ROOT_RECORD = f"{DRIVE_ID}:root:{ROOT}"
ANA = "11111111-aaaa-4aaa-8aaa-111111111111"
BOB = "22222222-bbbb-4bbb-8bbb-222222222222"
CAROL = "33333333-cccc-4ccc-8ccc-333333333333"
ANA_EMAIL, BOB_EMAIL = "ana@contoso.com", "bob@contoso.com"
ANA_UPN = "ana.lopez@contoso.onmicrosoft.com"
MARK = f"/services/connectors/{CONNECTOR_ID}/sharepoint/created_by_applied"
NOT_FOUND_TOLD = f"/services/connectors/{CONNECTOR_ID}/sharepoint/created_by_not_found"
SITE_REST = "/sites/eng/_api/web"
PAGES = f"/v1.0/sites/{SITE_ID}/pages"
MODES = ["folder", "record_group", "status", "stage_by_field", "stage_by_state", "requeue"]

BY_ANA = {"user": {"id": ANA, "displayName": "Ana", "email": ANA_EMAIL}}
BY_ANA_ID_ONLY = {"user": {"id": ANA, "displayName": "Ana"}}
BY_BOB = {"user": {"id": BOB, "displayName": "Bob", "email": BOB_EMAIL}}
BY_APP = {"application": {"id": "app-1", "displayName": "Flow"}}
BY_SYSTEM = {"user": {"displayName": "System Account"}}

EVERYTHING = {ROOT_RECORD, "d", "a1", "b1", "a3", "x", "x1", "s1", "s2", "n1"}
FOLDERS = {ROOT_RECORD, "d", "x"}


def folder(item_id: str, name: str, parent: str = ROOT, *, children: int = 1,
           created_by: dict | None = BY_BOB) -> dict[str, Any]:
    return {
        "id": item_id, "name": name, "eTag": f"e-{item_id}", "size": 0, "webUrl": f"{SITE_URL}/Documents/{name}",
        "createdDateTime": CREATED, "lastModifiedDateTime": MODIFIED, "folder": {"childCount": children},
        "parentReference": {"driveId": DRIVE_ID, "id": parent}, "createdBy": created_by,
    }


def file(item_id: str, name: str, parent: str = ROOT, *, created_by: dict | None = BY_ANA,
         etag: str = "e1") -> dict[str, Any]:
    item = file_item(item_id, name, etag=etag, parent_id=parent)
    del item["parentReference"]["path"]
    if created_by is not None:
        item["createdBy"] = created_by
    return item


def read_of(item: dict[str, Any], path: str = "") -> dict[str, Any]:
    return {**item, "parentReference": {**item["parentReference"], "path": f"/drives/{DRIVE_ID}/root:{path}"}}


TREE = {
    "d": (folder("d", "Docs", children=3), ""),
    "a1": (file("a1", "ana.pdf", "d"), "/Docs"),
    "b1": (file("b1", "bob.pdf", "d", created_by=BY_BOB), "/Docs"),
    "a3": (file("a3", "ana-id.pdf", "d", created_by=BY_ANA_ID_ONLY), "/Docs"),
    "x": (folder("x", "Excluded", created_by=BY_ANA), ""),
    "x1": (file("x1", "x1.pdf", "x"), "/Excluded"),
    "s1": (file("s1", "app.pdf", created_by=BY_APP), ""),
    "s2": (file("s2", "sys.pdf", created_by=BY_SYSTEM), ""),
    "n1": (file("n1", "none.pdf", created_by=None), ""),
}


class Library:
    """The library's delta (a full listing without a token, ``changes`` after one), reads of its items, and the
    children of each folder as ``items`` holds them now."""

    def __init__(self, api: Any) -> None:  # noqa: ANN401
        self.api = api
        self.items = {item_id: item for item_id, (item, _) in TREE.items()}
        self.changes: dict[str, tuple[list[dict[str, Any]], str]] = {}
        api.on("GET", delta_path(), self._delta)
        for item_id, (item, path) in TREE.items():
            self.serve(item_id, read_of(item, path))
        self.serve(ROOT, root_item())

    def serve(self, item_id: str, answer: object) -> None:
        self.api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/{item_id}", answer)
        if item_id == ROOT or (isinstance(answer, dict) and "folder" in answer):
            self.api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/{item_id}/children",
                        lambda request, i=item_id: self._children(i))

    def add(self, item: dict[str, Any], path: str = "") -> None:
        self.items[item["id"]] = item
        self.serve(item["id"], read_of(item, path))

    def _children(self, folder_id: str) -> httpx.Response:
        return json_response(page([read_of(i) for i in self.items.values() if i["parentReference"]["id"] == folder_id]))

    def _delta(self, request: httpx.Request) -> httpx.Response:
        token = self.api.query(request).get("token")
        if token is None:
            return json_response(page([root_item(), *self.items.values()], delta_link=delta_url("d1")))
        items, after = self.changes.get(token, ([], token))
        return json_response(page(items, delta_link=delta_url(after)))

    def full_listings(self) -> int:
        return sum(1 for r in self.api.calls("GET", delta_path()) if "token" not in self.api.query(r))


ANA_ROW = {"id": ANA, "displayName": "Ana", "mail": ANA_EMAIL, "userPrincipalName": ANA_UPN, "accountEnabled": True}
BOB_ROW = {"id": BOB, "displayName": "Bob", "mail": BOB_EMAIL, "userPrincipalName": BOB_EMAIL, "accountEnabled": True}
# The users as the store keeps them (mail, not sign-in name), and the sign-in names the listing gives.
USERS = [SimpleNamespace(source_user_id=ANA, email=ANA_EMAIL), SimpleNamespace(source_user_id=BOB, email=BOB_EMAIL)]
PRINCIPAL_NAMES = {ANA: ANA_UPN, BOB: BOB_EMAIL}


def serve_users(api: Any, *rows: dict[str, Any]) -> None:  # noqa: ANN401
    api.on("GET", "/v1.0/users", page(list(rows), count=len(rows)))


def serve_site(api: Any) -> None:  # noqa: ANN401
    rest = {"d": {"results": []}}
    serve_users(api, ANA_ROW, BOB_ROW)
    api.on("GET", "/v1.0/groups/delta", page([], delta_link=f"{GRAPH}/groups/delta?$deltatoken=D1"))
    api.on("GET", "/v1.0/groups", page([]))
    api.on("GET", "/v1.0/sites", page([]))
    api.on("GET", f"/v1.0/sites/{SITE_ID}", site_payload())
    api.on("GET", f"/v1.0/sites/{SITE_ID}/sites", page([]))
    api.on("GET", f"{SITE_REST}/sitegroups", rest)
    api.on("GET", f"{SITE_REST}/roleassignments", rest)
    api.on("GET", drive_path(), page([drive_payload()]))
    api.on("GET", f"/v1.0/drives/{DRIVE_ID}/root", root_item())
    api.on("GET", PAGES, page([]))
    serve_library_permissions(api)
    serve_site_pages_permissions(api)


@pytest.fixture(autouse=True)
def fresh_notice_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(BaseConnector, "_notification_cache", {})


@pytest.fixture
def api(cloud: Any, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    route_sharepoint_http(monkeypatch, cloud)
    serve_site(cloud)
    return cloud


@pytest.fixture
def library(api: Any) -> Library:  # noqa: ANN401
    return Library(api)


@pytest.fixture
async def connector(api: Any, library: Library, db: Any, checkpoints: Any) -> SharePointConnector:  # noqa: ANN401
    return await ready_connector(api, db, checkpoints)


def set_filter(connector: SharePointConnector, *values: str, operator: str = "in",
               folders: list[str] | None = None) -> None:
    sync_values: dict[str, Any] = {}
    if values:
        sync_values["created_by"] = {"operator": operator, "type": "list", "value": list(values)}
    if folders:
        sync_values["folder_ids"] = {"operator": "not_in", "type": "list", "value": folders}
    connector.config_service.config["filters"] = {"sync": {"values": sync_values}}


def stored(db: Any) -> set[str]:  # noqa: ANN401
    return {record.external_record_id for record in db.records.values()}


def sent(connector: SharePointConnector, title_part: str) -> list[dict[str, Any]]:
    return [n for n in connector._notification_service.sent if title_part in str(n.get("title"))]


def mark(connector: SharePointConnector) -> object:
    return connector.config_service.values.get(MARK, "absent")


def scope_of(*values: str, operator: str = "in") -> CreatedByScope:
    sync = FilterCollection.from_dict({"created_by": {"operator": operator, "type": "list", "value": list(values)}})
    return CreatedByScope.from_filters(sync)


def key_of(*values: str, operator: str = "in", users: list[Any] = USERS) -> str:
    """The mark a sync writes once it applied this filter, resolved among ``users``."""
    return scope_of(*values, operator=operator).located(users, PRINCIPAL_NAMES).key()


def told(connector: SharePointConnector) -> object:
    return connector.config_service.values.get(NOT_FOUND_TOLD, "absent")


async def sync(connector: SharePointConnector, *, full: bool = False) -> None:
    if full:
        connector.drive_delta_sync_point.data_store_provider.sync_points.clear()
    await connector.run_sync()
    await asyncio.sleep(0)


# ---- In and Not in on a full sync ----------------------------------------------------------------------------------


class TestFullSync:
    async def test_in_syncs_only_the_named_creators_files_and_every_folder(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA)

        await sync(connector)

        assert stored(db) == FOLDERS | {"a1", "a3", "x1"}

    async def test_in_by_email_also_matches_a_file_that_names_its_creator_by_id_only(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, "ANA@contoso.com")

        await sync(connector)

        assert stored(db) == FOLDERS | {"a1", "a3", "x1"}

    async def test_not_in_leaves_out_the_named_creators_files_and_keeps_a_file_with_no_creator(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        """D-5: a file with no ``createdBy`` is by nobody the filter excludes."""
        set_filter(connector, BOB_EMAIL, operator="not_in")

        await sync(connector)

        assert stored(db) == EVERYTHING - {"b1"}

    async def test_an_app_the_system_account_or_no_creator_never_matches_in_and_is_kept_by_not_in(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA, BOB)
        await sync(connector)
        assert not {"s1", "s2", "n1"} & stored(db)

        set_filter(connector, ANA, operator="not_in")
        await sync(connector)
        assert {"s1", "s2", "n1"} <= stored(db)

    async def test_not_in_keeps_a_file_whose_creator_names_only_a_device(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        library.add(file("v1", "scan.pdf", created_by={"device": {"id": "scanner-1", "displayName": "Scanner"}}))
        set_filter(connector, BOB, operator="not_in")

        await sync(connector)

        assert "v1" in stored(db)

    async def test_without_the_filter_nothing_is_left_out_and_no_mark_is_written(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        await sync(connector)
        await sync(connector)

        assert stored(db) == EVERYTHING
        assert mark(connector) == "absent"
        assert connector.config_service.writes == []

    async def test_a_value_that_is_not_a_user_id_or_an_email_stops_the_sync_before_anything_is_written(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, "Bob Smith")

        with pytest.raises(FilterSettingsUnavailableError):
            await sync(connector)
        await asyncio.sleep(0)

        assert db.records == {}
        notice = sent(connector, "Created by filter cannot be read")
        assert len(notice) == 1 and "Bob Smith" not in notice[0]["message"]

    def test_a_save_with_such_a_value_is_refused_by_position(self) -> None:
        problems = SharePointConnector.sync_filter_problems(
            {"created_by": {"operator": "in", "value": [ANA, "bob smith", "", "mailto:bob@contoso.com"]}}
        )
        assert problems == [
            "Created by: entry 2 is not an Entra user object ID, a sign-in name or an email.",
            "Created by: entry 4 is not an Entra user object ID, a sign-in name or an email.",
        ]


# ---- changes ---------------------------------------------------------------------------------------------------------


class TestChanges:
    async def test_a_new_filter_lists_the_library_in_full_once_removes_what_it_leaves_out_and_tells_the_admin(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        await sync(connector)
        set_filter(connector, BOB, operator="not_in")

        await sync(connector)

        assert stored(db) == EVERYTHING - {"b1"}
        assert library.full_listings() == 2, "the incremental run listed the library in full"
        assert mark(connector) == {"applied": key_of(BOB, operator="not_in")}
        removed = sent(connector, "Created by filter leaves out were removed")
        assert len(removed) == 1 and removed[0]["message"].startswith("1 file(s)")

        writes = len(connector.config_service.writes)
        await sync(connector)
        assert library.full_listings() == 2, "applied: the next run reads changes only"
        assert len(connector.config_service.writes) == writes
        assert len(sent(connector, "were removed")) == 1

    async def test_a_cleared_filter_brings_the_left_out_files_back(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA)
        await sync(connector)
        assert "b1" not in stored(db)
        set_filter(connector)

        await sync(connector)

        assert stored(db) == EVERYTHING
        assert mark(connector) == {"applied": ""}

    async def test_delta_does_not_write_a_new_file_the_filter_leaves_out_and_removes_a_stored_one_it_reports(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA)
        await sync(connector)
        # A file stored while the filter was not in force, which delta now reports changed.
        db.records["b1"] = db.records["a1"].model_copy(update={"id": "rec-b1", "external_record_id": "b1"})
        new = file("b2", "bob2.pdf", "d", created_by=BY_BOB)
        library.add(new, "/Docs")
        library.changes["d1"] = ([new, file("b1", "bob.pdf", "d", created_by=BY_BOB, etag="e2")], "d2")

        await sync(connector)

        assert not {"b1", "b2"} & stored(db)
        assert library.full_listings() == 1

    async def test_a_child_listed_under_a_new_folder_is_left_out_by_its_creator(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """With the folder filter on, delta's new folder has its children listed (``_list_below``)."""
        set_filter(connector, BOB, operator="not_in", folders=[f"{DRIVE_ID}:x"])
        await sync(connector)
        new_folder = folder("nf", "New", children=2, created_by=BY_ANA)
        library.add(new_folder)
        library.add(file("c1", "c1.pdf", "nf", created_by=BY_BOB), "/New")
        library.add(file("c2", "c2.pdf", "nf"), "/New")
        library.changes["d1"] = ([new_folder], "d2")

        await sync(connector)

        assert {"nf", "c2"} <= stored(db)
        assert "c1" not in stored(db)

    async def test_with_the_folder_filter_a_file_must_pass_both(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA, folders=[f"{DRIVE_ID}:x"])

        await sync(connector)

        assert stored(db) == {ROOT_RECORD, "d", "a1", "a3"}

    async def test_a_run_that_could_not_read_a_part_does_not_mark_the_filter_applied_and_lists_no_library_twice(
        self, connector: SharePointConnector, api: Any, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        await sync(connector)
        set_filter(connector, ANA)
        api.on("GET", PAGES, graph_error(403, "accessDenied"))

        with left_out(connector, "pages of site"):
            await sync(connector)
        assert mark(connector) != {"applied": key_of(ANA)}

        api.on("GET", PAGES, page([]))
        await sync(connector)
        assert library.full_listings() == 2, "the library itself was read whole with the filter"
        assert mark(connector) == {"applied": key_of(ANA)}
        assert "b1" not in stored(db)


# ---- held ------------------------------------------------------------------------------------------------------------


class TestHeld:
    async def test_an_in_value_no_user_has_removes_nothing_and_the_admin_is_told_once(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, BOB, operator="not_in")
        await sync(connector)
        set_filter(connector)
        await sync(connector)
        assert stored(db) == EVERYTHING
        set_filter(connector, ANA, "carol@contoso.com")
        changed = file("b1", "bob.pdf", "d", created_by=BY_BOB, etag="e2")
        new = file("b2", "bob2.pdf", "d", created_by=BY_BOB)
        library.add(new, "/Docs")
        library.changes["d1"] = ([changed, new], "d2")
        listings = library.full_listings()

        await sync(connector)

        assert stored(db) >= EVERYTHING, "nothing removed"
        assert db.records["b1"].external_revision_id == "e2", "a stored file is still written as the source has it"
        assert "b2" not in stored(db), "a new file by someone else is not written"
        assert library.full_listings() == listings
        assert mark(connector) == {"applied": None}
        notice = sent(connector, "Created by filter were not found")
        assert len(notice) == 1 and "entry 2" in notice[0]["message"] and "carol" not in notice[0]["message"]
        assert told(connector) == {"told": ["email:carol@contoso.com"], "not_in": False}

        BaseConnector._notification_cache.clear()  # the record alone keeps it to once
        await sync(connector)
        assert len(sent(connector, "Created by filter were not found")) == 1

        set_filter(connector, ANA)
        await sync(connector)
        assert stored(db) == FOLDERS | {"a1", "a3", "x1"}

    async def test_a_not_in_value_that_matches_nobody_does_not_hold_and_the_admin_is_told_once(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, BOB, "carol@contoso.com", operator="not_in")

        await sync(connector)
        await sync(connector)

        assert stored(db) == EVERYTHING - {"b1"}
        assert mark(connector) == {"applied": key_of(BOB, "carol@contoso.com", operator="not_in")}
        notice = sent(connector, "were not found")
        assert len(notice) == 1, "told once, by the record, not by the notice back-off"
        assert "entry 2 matches no user" in notice[0]["message"] and "carol" not in notice[0]["message"]
        assert told(connector) == {"told": ["email:carol@contoso.com"], "not_in": True}


# ---- reindex -------------------------------------------------------------------------------------------------------


async def reindexed_world(connector: SharePointConnector, db: Any, *, applied: bool = True) -> None:  # noqa: ANN401
    """Everything synced before the filter (Not in Bob), then the filter saved; ``applied``: a sync applied it."""
    await sync(connector)
    for record in db.records.values():
        record.org_id, record.indexing_status = db.org_id, ProgressStatus.QUEUED.value
    set_filter(connector, BOB, operator="not_in")
    if applied:
        connector.config_service.values[MARK] = {"applied": key_of(BOB, operator="not_in")}
    connector.sync_filters = FilterCollection()


async def run_reindex(connector: SharePointConnector, db: Any, mode: str, names: list[str]) -> None:  # noqa: ANN401
    service = reindex_service()
    records = [db.records[name] for name in names]
    serve_batches(service, mode, [records])
    if mode == "requeue":
        await service._requeue_records(connector, CONNECTOR_ID, db.org_id, [r.id for r in records])
        return
    await service._run_reindex(
        connector=connector, connector_name="sharepointonline", connector_id=CONNECTOR_ID, org_id=db.org_id,
        record_id=db.records["d"].id if mode == "folder" else None,
        record_group_id="rg1" if mode == "record_group" else None,
        depth=-1 if mode in ("folder", "record_group") else 0, user_key=None,
        status_filters=[ProgressStatus.QUEUED.value],
        stages={"stage_by_field": ["classify"], "stage_by_state": ["entities"]}.get(mode),
    )


def published(db: Any) -> list[str]:  # noqa: ANN401
    return [record.external_record_id for record in db.reindexed]


class TestReindex:
    @pytest.mark.parametrize("mode", MODES)
    async def test_a_file_the_filter_leaves_out_is_removed_and_never_published(
        self, connector: SharePointConnector, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        await reindexed_world(connector, db)

        await run_reindex(connector, db, mode, ["a1", "b1"])

        assert "b1" not in stored(db) and "b1" not in published(db)
        assert "a1" in stored(db) and "a1" in published(db)

    @pytest.mark.parametrize("mode", ["status", "stage_by_field"])
    async def test_nothing_is_removed_until_a_sync_applied_the_filter(
        self, connector: SharePointConnector, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        await reindexed_world(connector, db, applied=False)

        await run_reindex(connector, db, mode, ["a1", "b1"])

        assert "b1" in stored(db) and "b1" not in published(db)
        assert "a1" in published(db)

    async def test_the_reindex_itself_removes_a_left_out_file_once_applied_and_not_before(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        await reindexed_world(connector, db, applied=False)
        await connector.reindex_records([db.records["b1"]])
        assert "b1" in stored(db) and published(db) == []

        connector.config_service.values[MARK] = {"applied": key_of(BOB, operator="not_in")}
        await connector.reindex_records([db.records["b1"]])
        assert "b1" not in stored(db) and published(db) == []

    async def test_folders_are_never_left_out_by_it(self, connector: SharePointConnector, db: Any) -> None:  # noqa: ANN401
        await reindexed_world(connector, db)

        await run_reindex(connector, db, "status", ["d", ROOT_RECORD])

        assert sorted(published(db)) == sorted(["d", ROOT_RECORD])

    async def test_with_neither_filter_a_stage_re_run_reads_nothing_at_the_source(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        await reindexed_world(connector, db)
        set_filter(connector)
        library.api.requests.clear()

        await run_reindex(connector, db, "stage_by_field", ["a1", "b1"])

        assert sorted(published(db)) == ["a1", "b1"]
        assert library.api.graph_calls() == []


# ---- who a value names ---------------------------------------------------------------------------------------------


class TestIdentity:
    """A value names the person whether the admin typed the object ID, the sign-in name or the mail."""

    async def test_not_in_by_sign_in_name_leaves_out_that_persons_files(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA_UPN.upper(), operator="not_in")

        await sync(connector)

        assert stored(db) == EVERYTHING - {"a1", "a3", "x1"}
        assert sent(connector, "were not found") == []

    async def test_in_by_sign_in_name_syncs_that_persons_files_and_does_not_hold(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA_UPN)

        await sync(connector)

        assert stored(db) == FOLDERS | {"a1", "a3", "x1"}
        assert mark(connector) == {"applied": key_of(ANA_UPN)}

    async def test_a_user_listed_after_the_filter_applied_is_left_out_on_the_next_run(
        self, connector: SharePointConnector, api: Any, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        serve_users(api, BOB_ROW)
        set_filter(connector, ANA_EMAIL, operator="not_in")
        await sync(connector)
        assert {"a1", "a3", "x1"} <= stored(db), "Ana is not listed yet: her files name her by object ID only"
        assert len(sent(connector, "were not found")) == 1

        serve_users(api, ANA_ROW, BOB_ROW)
        await sync(connector)

        assert not {"a1", "a3", "x1"} & stored(db)
        assert library.full_listings() == 2, "what the value resolves to changed: the run lists in full once"
        assert mark(connector) == {"applied": key_of(ANA_EMAIL, operator="not_in")}
        assert told(connector) == {"told": [], "not_in": True}


# ---- more changes of the filter ------------------------------------------------------------------------------------


class TestFilterChanges:
    async def test_in_to_not_in_lists_once_then_reads_changes(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA)
        await sync(connector)
        assert library.full_listings() == 1
        set_filter(connector, ANA, operator="not_in")
        await sync(connector)
        assert library.full_listings() == 2
        assert stored(db) == EVERYTHING - {"a1", "a3", "x1"}
        await sync(connector)
        assert library.full_listings() == 2

    async def test_a_value_added_or_removed_lists_again_a_re_ordered_or_re_cased_one_does_not(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, BOB, operator="not_in")
        await sync(connector)
        set_filter(connector, BOB, ANA_EMAIL, operator="not_in")
        await sync(connector)
        assert library.full_listings() == 2
        assert not {"a1", "a3", "x1", "b1"} & stored(db)
        set_filter(connector, ANA_EMAIL.upper(), BOB.upper(), BOB, operator="not_in")
        await sync(connector)
        assert library.full_listings() == 2, "same meaning: no relist"
        set_filter(connector, ANA_EMAIL, operator="not_in")
        await sync(connector)
        assert library.full_listings() == 3, "value removed: relist"
        assert "b1" in stored(db)

    async def test_a_mark_that_cannot_be_read_stops_the_run_before_any_write(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA)
        await sync(connector)
        before = dict(db.records)
        set_filter(connector, BOB, operator="not_in")
        real = connector.config_service.get_config

        async def failing(path: str, *a: Any, **kw: Any) -> Any:  # noqa: ANN401
            if path == MARK:
                raise ConnectionError("kv down")
            return await real(path, *a, **kw)

        connector.config_service.get_config = failing
        with pytest.raises(FilterSettingsUnavailableError):
            await sync(connector)
        assert db.records.keys() == before.keys()

    async def test_a_mark_that_cannot_be_cleared_stops_the_run_before_any_write(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA)
        await sync(connector)
        before = set(db.records)
        set_filter(connector, BOB, operator="not_in")
        real = connector.config_service.set_config

        async def refusing(path: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
            if path == MARK:
                return False
            return await real(path, value, **kw)

        connector.config_service.set_config = refusing
        with pytest.raises(FilterSettingsUnavailableError):
            await sync(connector)
        assert set(db.records) == before

    async def test_a_mark_refused_at_the_end_stays_cleared_and_the_next_run_saves_it(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        await sync(connector)
        set_filter(connector, BOB, operator="not_in")
        real = connector.config_service.set_config

        async def refuse_applied(path: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
            if path == MARK and value.get("applied") is not None:
                return False
            return await real(path, value, **kw)

        connector.config_service.set_config = refuse_applied
        await sync(connector)
        assert "b1" not in stored(db)
        assert mark(connector) == {"applied": None}
        connector.config_service.set_config = real
        await sync(connector)
        assert library.full_listings() == 2, "the library has a mark of its own"
        assert mark(connector) == {"applied": key_of(BOB, operator="not_in")}

    async def test_a_mark_write_that_raises_at_the_end_fails_the_run_and_the_next_one_saves_it(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        await sync(connector)
        set_filter(connector, BOB, operator="not_in")
        real = connector.config_service.set_config

        async def raising(path: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
            if path == MARK and value.get("applied") is not None:
                raise ConnectionError("kv down")
            return await real(path, value, **kw)

        connector.config_service.set_config = raising
        with pytest.raises(ConnectionError):
            await sync(connector)
        connector.config_service.set_config = real
        await sync(connector)
        assert library.full_listings() == 2, "the library has a mark of its own"
        assert mark(connector) == {"applied": key_of(BOB, operator="not_in")}
        assert "b1" not in stored(db)

    async def test_a_removal_the_store_refuses_keeps_the_mark_off_and_the_next_run_removes_it(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        await sync(connector)
        set_filter(connector, BOB, operator="not_in")
        real = db.on_record_deleted
        b1_id = db.records["b1"].id

        refused: list[str] = []

        async def refuse_b1(record_id: str, **kw: Any) -> None:  # noqa: ANN401
            if record_id == b1_id:
                refused.append(record_id)
                raise RuntimeError("store refused")
            await real(record_id, **kw)

        db.on_record_deleted = refuse_b1
        # A file the filter leaves out is still stored: the run says it is not complete.
        with pytest.raises(SharePointSyncIncomplete):
            await sync(connector)
        assert refused == [b1_id]
        assert "b1" in stored(db)
        assert mark(connector) != {"applied": key_of(BOB, operator="not_in")}
        db.on_record_deleted = real
        await sync(connector)
        assert "b1" not in stored(db)
        assert mark(connector) == {"applied": key_of(BOB, operator="not_in")}

    async def test_a_move_a_rename_or_an_edit_by_someone_else_keeps_the_creator(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, BOB, operator="not_in")
        await sync(connector)
        moved_a1 = file("a1", "renamed-by-bob.pdf", etag="e2")
        moved_a1["lastModifiedBy"] = BY_BOB
        edited_b1 = file("b1", "bob-edited.pdf", "x", created_by=BY_BOB, etag="e3")
        edited_b1["lastModifiedBy"] = BY_ANA
        library.add(moved_a1)
        library.add(edited_b1, "/Excluded")
        library.changes["d1"] = ([moved_a1, edited_b1], "d2")

        await sync(connector)

        assert db.records["a1"].record_name == "renamed-by-bob.pdf"
        assert "b1" not in stored(db)
        assert library.full_listings() == 1

    async def test_a_kept_folder_holding_only_left_out_files_stays_and_an_excluded_folder_wins(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, BOB)
        await sync(connector)
        assert "x" in stored(db) and "x1" not in stored(db)
        set_filter(connector, ANA, folders=[f"{DRIVE_ID}:x"])
        await sync(connector)
        assert "x1" not in stored(db) and "a1" in stored(db)

    async def test_a_change_costs_one_full_listing_and_an_unchanged_run_reads_no_record(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        await sync(connector)
        reads = {"n": 0}
        real = db.get_record_by_external_id

        async def counting(*a: Any, **kw: Any) -> Any:  # noqa: ANN401
            reads["n"] += 1
            return await real(*a, **kw)

        db.get_record_by_external_id = counting
        set_filter(connector, ANA)
        await sync(connector)
        assert library.full_listings() == 2
        reads["n"] = 0
        await sync(connector)
        assert library.full_listings() == 2 and reads["n"] == 0


# ---- the admin's notice --------------------------------------------------------------------------------------------


class TestNotice:
    async def test_it_is_sent_again_after_the_filter_is_cleared_and_set_again(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA, "carol@contoso.com")
        await sync(connector)
        assert len(sent(connector, "were not found")) == 1
        set_filter(connector)
        await sync(connector)
        assert told(connector) == {"told": [], "not_in": False}
        set_filter(connector, ANA, "carol@contoso.com")
        await sync(connector)
        assert len(sent(connector, "were not found")) == 2

    async def test_it_names_the_entry_by_its_position_in_the_saved_list(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA, " ", "carol@contoso.com")
        await sync(connector)
        notice = sent(connector, "were not found")
        assert len(notice) == 1 and "entry 3 is not a user" in notice[0]["message"]

    async def test_a_record_that_cannot_be_written_does_not_stop_the_sync(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA, "carol@contoso.com")
        real = connector.config_service.set_config

        async def failing(path: str, value: Any, **kw: Any) -> Any:  # noqa: ANN401
            if path == NOT_FOUND_TOLD:
                raise ConnectionError("kv down")
            return await real(path, value, **kw)

        connector.config_service.set_config = failing
        await sync(connector)
        assert {"a1", "a3", "x1"} <= stored(db), "the sync ran on"
        assert len(sent(connector, "were not found")) == 1


# ---- pages ---------------------------------------------------------------------------------------------------------


def _site_page(page_id: str, created_by: dict[str, Any]) -> dict[str, Any]:
    return {"@odata.type": "#microsoft.graph.sitePage", "id": page_id, "name": f"{page_id}.aspx", "title": page_id,
            "eTag": f"pe-{page_id}", "webUrl": f"{SITE_URL}/SitePages/{page_id}.aspx",
            "createdDateTime": CREATED, "lastModifiedDateTime": MODIFIED, "createdBy": created_by}


class TestPages:
    @pytest.mark.parametrize(("operator", "value"), [("in", ANA), ("not_in", BOB)])
    async def test_a_page_by_someone_the_filter_leaves_out_is_kept(
        self, connector: SharePointConnector, api: Any, db: Any, operator: str, value: str,  # noqa: ANN401
    ) -> None:
        """A guard: pages are not drive items and never meet the filter."""
        api.on("GET", PAGES, page([_site_page("pgb", BY_BOB), _site_page("pgn", {})]))
        await sync(connector)
        assert {"pgb", "pgn"} <= stored(db)
        set_filter(connector, value, operator=operator)
        await sync(connector)
        await sync(connector)
        assert {"pgb", "pgn"} <= stored(db)


# ---- an item a complete listing left out ---------------------------------------------------------------------------


class TestUnlisted:
    async def test_a_file_the_filter_leaves_out_is_out_of_scope_and_kept_while_the_filter_holds(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        await sync(connector)
        connector._created_by = scope_of(BOB, operator="not_in").located(USERS)
        assert await connector._probe_unlisted_drive_item(DRIVE_ID, "b1") is Unlisted.OUT_OF_SCOPE
        assert await connector._probe_unlisted_drive_item(DRIVE_ID, "a1") is Unlisted.KEPT
        assert await connector._probe_unlisted_drive_item(DRIVE_ID, "n1") is Unlisted.KEPT

        connector._created_by = scope_of(ANA, "carol@contoso.com").located(USERS)
        assert connector._created_by.held
        assert await connector._probe_unlisted_drive_item(DRIVE_ID, "b1") is Unlisted.KEPT


class TestReindexMore:
    async def test_not_in_publishes_a_file_with_no_creator(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        await reindexed_world(connector, db)

        await run_reindex(connector, db, "status", ["n1", "b1"])

        assert "n1" in stored(db) and "n1" in published(db)
        assert "b1" not in stored(db)

    async def test_a_sign_in_name_is_resolved_as_the_sync_resolved_it(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        """The store keeps Ana's mail only: the reindex finds her through the mark the sync wrote."""
        await reindexed_world(connector, db)
        set_filter(connector, ANA_UPN, operator="not_in")
        connector.config_service.values[MARK] = {"applied": key_of(ANA_UPN, operator="not_in")}

        await run_reindex(connector, db, "status", ["a1", "b1"])

        assert "a1" not in stored(db) and "a1" not in published(db)
        assert "b1" in published(db)

    async def test_a_sign_in_name_a_sync_resolved_counts_before_the_filter_is_applied(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        """A sync saved what Ana's sign-in name resolves to and stopped before it marked the filter applied. The store
        keeps her mail only: the reindex still finds her by what was saved, so her file is not sent."""
        await reindexed_world(connector, db, applied=False)
        set_filter(connector, ANA_UPN, operator="not_in")
        connector.config_service.values[RESOLVED] = {"resolved": key_of(ANA_UPN, operator="not_in")}

        await run_reindex(connector, db, "status", ["a1", "b1"])

        assert "a1" in stored(db) and "a1" not in published(db)
        assert "b1" in published(db)

    async def test_while_an_in_user_is_no_longer_stored_nothing_is_removed(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        """A mark written while Carol was listed; she is gone from the store since: the filter holds (D-3)."""
        await reindexed_world(connector, db)
        set_filter(connector, ANA, "carol@contoso.com")
        with_carol = [*USERS, SimpleNamespace(source_user_id=CAROL, email="carol@contoso.com")]
        connector.config_service.values[MARK] = {"applied": key_of(ANA, "carol@contoso.com", users=with_carol)}

        await run_reindex(connector, db, "status", ["b1", "a1"])

        assert "b1" in stored(db) and "b1" not in published(db)
        assert "a1" in published(db)

    async def test_a_file_that_cannot_be_read_is_neither_removed_nor_published(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        await reindexed_world(connector, db)
        reads = {"n": 0}

        def first_refused(request: httpx.Request) -> httpx.Response:
            reads["n"] += 1
            return graph_error(403, "accessDenied") if reads["n"] == 1 else json_response(read_of(TREE["b1"][0], "/Docs"))

        library.serve("b1", first_refused)

        await run_reindex(connector, db, "status", ["a1", "b1"])

        assert reads["n"] >= 1
        assert "b1" in stored(db) and "b1" not in published(db)
        assert "a1" in published(db)


# ---- a value keeps what it resolved to ------------------------------------------------------------------

ANA_FILES = {"a1", "a3", "x1"}
RESOLVED = f"/services/connectors/{CONNECTOR_ID}/sharepoint/created_by_resolved"


def cut_listing(api: Any, *rows: dict[str, Any]) -> None:  # noqa: ANN401
    """A user listing that ends short of the directory's count: not complete, not trusted."""
    api.on("GET", "/v1.0/users", page(list(rows), count=len(rows) + 1))


async def sync_cut(connector: SharePointConnector) -> None:
    # A cut listing is a skipped part: the run ends incomplete.
    with contextlib.suppress(SharePointSyncIncomplete):
        await sync(connector)


class TestCutListing:
    """Ana is applied in a complete run, then the next run's user listing is cut and leaves her out."""

    async def test_not_in_by_sign_in_name_keeps_the_persons_files_out(
        self, connector: SharePointConnector, api: Any, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA_UPN, operator="not_in")
        await sync(connector)
        assert not ANA_FILES & stored(db)

        cut_listing(api, BOB_ROW)
        await sync_cut(connector)

        assert not ANA_FILES & stored(db), "a cut listing widened Not in: Ana's files are back"

    async def test_not_in_by_sign_in_name_does_not_tell_that_the_entry_matches_no_user(
        self, connector: SharePointConnector, api: Any, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA_UPN, operator="not_in")
        await sync(connector)

        cut_listing(api, BOB_ROW)
        await sync_cut(connector)

        assert sent(connector, "were not found") == [], "a cut listing is not evidence the entry matches nobody"

    @pytest.mark.parametrize("value", [ANA_EMAIL, ANA], ids=["mail", "id"])
    async def test_not_in_by_mail_or_id_keeps_the_persons_files_out(
        self, connector: SharePointConnector, api: Any, db: Any, value: str,  # noqa: ANN401
    ) -> None:
        set_filter(connector, value, operator="not_in")
        await sync(connector)

        cut_listing(api, BOB_ROW)
        await sync_cut(connector)

        assert not ANA_FILES & stored(db)

    @pytest.mark.parametrize("operator", ["in", "not_in"])
    @pytest.mark.parametrize("value", [ANA_EMAIL, ANA, ANA_UPN], ids=["mail", "id", "upn"])
    async def test_a_cut_listing_neither_relists_nor_clears_the_mark_on_its_run_or_the_next(
        self, connector: SharePointConnector, api: Any, library: Library, db: Any,  # noqa: ANN401
        value: str, operator: str,
    ) -> None:
        set_filter(connector, value, operator=operator)
        await sync(connector)
        applied = mark(connector)
        listings = library.full_listings()

        cut_listing(api, BOB_ROW)
        await sync_cut(connector)
        assert library.full_listings() == listings, "the cut listing made the run list every library in full"
        assert mark(connector) == applied, "the cut listing cleared the mark"

        serve_users(api, ANA_ROW, BOB_ROW)
        await sync(connector)
        assert library.full_listings() == listings, "the next complete run listed every library in full"
        assert mark(connector) == applied

    async def test_a_first_sync_under_not_in_writes_no_file_by_someone_a_cut_listing_left_out(
        self, connector: SharePointConnector, api: Any, db: Any,  # noqa: ANN401
    ) -> None:
        """Not in Ana's sign-in name from the first run, whose listing is cut and leaves Ana out: her sign-in name
        names nobody yet, and any creator the listing did not name may be her. Their new files wait for a complete
        listing; files by Bob, an app or no one are written. The next complete run lists in full and applies it."""
        set_filter(connector, ANA_UPN, operator="not_in")
        cut_listing(api, BOB_ROW)

        await sync_cut(connector)

        assert not ANA_FILES & stored(db), "a cut listing let files by the excluded person in"
        assert {"b1", "s1", "s2", "n1"} <= stored(db)
        assert mark(connector) in ("absent", {"applied": None})

        serve_users(api, ANA_ROW, BOB_ROW)
        await sync(connector)

        assert not ANA_FILES & stored(db)
        assert {"b1", "s1", "s2", "n1"} <= stored(db)
        assert mark(connector) == {"applied": key_of(ANA_UPN, operator="not_in")}

    async def test_not_in_with_a_cut_listing_writes_no_new_file_by_a_stored_user_it_left_out(
        self, connector: SharePointConnector, api: Any, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """Ana was synced before the filter; Not in her sign-in name is set, and the next listing is cut and leaves her
        out. She is still stored, but this listing did not name her: her new file waits for a complete listing."""
        await sync(connector)
        set_filter(connector, ANA_UPN, operator="not_in")
        new = file("a4", "ana4.pdf", "d", created_by=BY_ANA)
        library.add(new, "/Docs")
        library.changes["d1"] = ([new], "d2")
        cut_listing(api, BOB_ROW)

        await sync_cut(connector)

        assert "a4" not in stored(db), "a cut listing let a new file by the excluded person in"
        assert "b1" in stored(db)

    async def test_after_a_cut_listing_a_file_by_someone_unlisted_is_written_once_the_listing_is_complete(
        self, connector: SharePointConnector, api: Any, db: Any,  # noqa: ANN401
    ) -> None:
        """Not in a sign-in name nobody has: the cut run leaves Ana's new files out, the complete run writes them."""
        set_filter(connector, "nobody@contoso.onmicrosoft.com", operator="not_in")
        cut_listing(api, BOB_ROW)
        await sync_cut(connector)
        assert not ANA_FILES & stored(db)

        serve_users(api, ANA_ROW, BOB_ROW)
        await sync(connector)

        assert ANA_FILES <= stored(db)

    async def test_a_new_file_left_out_by_a_cut_run_is_written_by_the_next_complete_one(
        self, connector: SharePointConnector, api: Any, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """The same between two complete runs. The change list names Ana's new file only once, so the library is listed in full."""
        set_filter(connector, "nobody@contoso.onmicrosoft.com", operator="not_in")
        await sync(connector)
        new = file("a4", "ana4.pdf", "d", created_by=BY_ANA)
        library.add(new, "/Docs")
        library.changes["d1"] = ([new], "d2")
        cut_listing(api, BOB_ROW)
        await sync_cut(connector)
        assert ANA_FILES <= stored(db) and "a4" not in stored(db)

        serve_users(api, ANA_ROW, BOB_ROW)
        await sync(connector)

        assert "a4" in stored(db)

    async def test_in_by_sign_in_name_does_not_hold_and_a_new_file_by_the_person_is_written(
        self, connector: SharePointConnector, api: Any, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA_UPN)
        await sync(connector)
        assert stored(db) == FOLDERS | ANA_FILES
        new = file("a4", "ana4.pdf", "d", created_by=BY_ANA)
        library.add(new, "/Docs")
        library.changes["d1"] = ([new], "d2")

        cut_listing(api, BOB_ROW)
        await sync_cut(connector)

        assert sent(connector, "were not found") == [], "told 'not a user of this tenant' on a cut listing"
        assert "a4" in stored(db), "held on a cut listing: Ana's new file is not synced"

    async def test_in_by_sign_in_name_a_cut_listing_never_widens(
        self, connector: SharePointConnector, api: Any, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA_UPN)
        await sync(connector)
        new = file("b2", "bob2.pdf", "d", created_by=BY_BOB)
        library.add(new, "/Docs")
        library.changes["d1"] = ([new], "d2")

        cut_listing(api, BOB_ROW)
        await sync_cut(connector)

        assert "b2" not in stored(db) and "b1" not in stored(db)


class TestKeptResolution:
    """On complete listings too: once a value names a person, it keeps naming them until the filter changes."""

    async def test_not_in_by_sign_in_name_after_the_sign_in_name_changes_keeps_the_files_out(
        self, connector: SharePointConnector, api: Any, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA_UPN, operator="not_in")
        await sync(connector)
        listings = library.full_listings()
        serve_users(api, {**ANA_ROW, "userPrincipalName": "ana.l@contoso.onmicrosoft.com"}, BOB_ROW)
        new = file("a4", "ana4.pdf", "d", created_by=BY_ANA)
        library.add(new, "/Docs")
        library.changes["d1"] = ([new], "d2")

        await sync(connector)

        assert not (ANA_FILES | {"a4"}) & stored(db), "a renamed sign-in name let Ana's files back under Not in"
        assert library.full_listings() == listings

    async def test_not_in_a_person_no_longer_listed_stays_out(
        self, connector: SharePointConnector, api: Any, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA_EMAIL, operator="not_in")
        await sync(connector)
        serve_users(api, BOB_ROW)
        db.app_users = [u for u in db.app_users if u.source_user_id != ANA]

        await sync(connector, full=True)

        assert not ANA_FILES & stored(db), "a person no longer listed: Not in let their files back"

    async def test_in_by_mail_after_the_mail_changes_does_not_hold(
        self, connector: SharePointConnector, api: Any, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA_EMAIL)
        await sync(connector)
        db.app_users = []  # the store keeps one row per user (the fake appends)
        serve_users(api, {**ANA_ROW, "mail": "ana.lopez@contoso.com"}, BOB_ROW)
        new = file("a4", "ana4.pdf", "d", created_by=BY_ANA_ID_ONLY)
        library.add(new, "/Docs")
        library.changes["d1"] = ([new], "d2")

        await sync(connector)

        assert sent(connector, "were not found") == []
        assert stored(db) == FOLDERS | ANA_FILES | {"a4"}

    async def test_a_new_key_is_added_and_applied_by_one_full_listing(
        self, connector: SharePointConnector, api: Any, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """Bob's mail later becomes the typed address too: what the value names grows, and is applied."""
        set_filter(connector, "robert@contoso.com", operator="not_in")
        await sync(connector)
        assert "b1" in stored(db)
        listings = library.full_listings()
        serve_users(api, ANA_ROW, {**BOB_ROW, "mail": "robert@contoso.com"})

        await sync(connector)

        assert "b1" not in stored(db)
        assert library.full_listings() == listings + 1

    async def test_changing_the_filter_resets_what_it_resolved_to(
        self, connector: SharePointConnector, api: Any, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA_UPN, operator="not_in")
        await sync(connector)
        serve_users(api, {**ANA_ROW, "userPrincipalName": "ana.l@contoso.onmicrosoft.com"}, BOB_ROW)
        set_filter(connector, ANA_UPN, BOB, operator="not_in")

        await sync(connector)

        assert ANA_FILES <= stored(db), "a changed filter resolves afresh: the old sign-in name names nobody"
        assert "b1" not in stored(db)
        assert len(sent(connector, "were not found")) == 1

    async def test_clearing_the_filter_and_setting_it_again_resolves_afresh(
        self, connector: SharePointConnector, api: Any, db: Any,  # noqa: ANN401
    ) -> None:
        """Cleared, then the same filter set again: that is a change too, so a sign-in name Ana no longer has names
        nobody, and her files come back."""
        set_filter(connector, ANA_UPN, operator="not_in")
        await sync(connector)
        assert not ANA_FILES & stored(db)
        set_filter(connector)
        await sync(connector)
        assert not connector.config_service.values.get(RESOLVED, {}).get("resolved")
        serve_users(api, {**ANA_ROW, "userPrincipalName": "ana.l@contoso.onmicrosoft.com"}, BOB_ROW)
        set_filter(connector, ANA_UPN, operator="not_in")

        await sync(connector)

        assert ANA_FILES <= stored(db), "the resolution kept from before the filter was cleared still names Ana"

    async def test_a_clearing_run_that_stops_before_the_mark_is_cleared_still_resolves_afresh(
        self, connector: SharePointConnector, api: Any, db: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
    ) -> None:
        """The filter is cleared, and the run stops after it forgets what the filter resolved to but before it clears
        the applied mark. The same filter set again still resolves afresh: the old mark is not used in its place."""
        set_filter(connector, ANA_UPN, operator="not_in")
        await sync(connector)
        set_filter(connector)
        module = SharePointConnector.__module__
        real = __import__(module, fromlist=["save_applied_key"]).save_applied_key

        async def stops(*_: object, **__: object) -> bool:
            raise RuntimeError("stopped")

        monkeypatch.setattr(f"{module}.save_applied_key", stops)
        with pytest.raises(RuntimeError):
            await sync(connector)
        monkeypatch.setattr(f"{module}.save_applied_key", real)
        assert mark(connector) == {"applied": key_of(ANA_UPN, operator="not_in")}, "the mark was cleared after all"
        serve_users(api, {**ANA_ROW, "userPrincipalName": "ana.l@contoso.onmicrosoft.com"}, BOB_ROW)
        set_filter(connector, ANA_UPN, operator="not_in")

        await sync(connector)

        assert ANA_FILES <= stored(db), "the mark of the filter applied before the clear still names Ana"

    async def test_a_run_that_stops_midway_keeps_what_was_resolved(
        self, connector: SharePointConnector, api: Any, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """A run that grows the resolution and stops before marking it applied: the next run, on a cut listing,
        still leaves out everyone the value named."""
        set_filter(connector, "robert@contoso.com", operator="not_in")
        await sync(connector)
        serve_users(api, ANA_ROW, {**BOB_ROW, "mail": "robert@contoso.com"})
        library.serve("x", graph_error(503, "serviceNotAvailable"))
        api.on("GET", delta_path(), lambda request: graph_error(503, "serviceNotAvailable"))
        with contextlib.suppress(Exception):
            await sync(connector)
        assert mark(connector) == {"applied": None}

        api.on("GET", delta_path(), library._delta)
        cut_listing(api, ANA_ROW)
        await sync_cut(connector)

        assert "b1" not in stored(db)

    async def test_while_the_filter_holds_what_was_resolved_is_still_kept(
        self, connector: SharePointConnector, api: Any, db: Any,  # noqa: ANN401
    ) -> None:
        """A held run clears the applied mark; what each value resolved to is kept apart from it, so a cut listing
        next does not make Ana's sign-in name 'not found' as well."""
        set_filter(connector, ANA_UPN, "dave@contoso.com")
        await sync(connector)
        assert mark(connector) == {"applied": None}
        assert len(sent(connector, "were not found")) == 1

        cut_listing(api, BOB_ROW)
        await sync_cut(connector)

        assert len(sent(connector, "were not found")) == 1, "a cut listing made Ana's sign-in name 'not found'"
        assert told(connector) == {"told": ["email:dave@contoso.com"], "not_in": False}

    async def test_what_was_resolved_cannot_be_read_stops_the_run(
        self, connector: SharePointConnector, api: Any, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA_UPN, operator="not_in")
        await sync(connector)
        real = connector.config_service.get_config

        async def unreadable(path: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if path == RESOLVED:
                raise ConnectionError("kv down")
            return await real(path, *args, **kwargs)

        connector.config_service.get_config = unreadable
        cut_listing(api, BOB_ROW)
        with pytest.raises(FilterSettingsUnavailableError):
            await sync(connector)
        assert not ANA_FILES & stored(db)


class TestRoundThreeGaps:
    async def test_a_deleted_file_is_removed_as_deleted_not_as_left_out(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, ANA)
        await sync(connector)
        library.changes["d1"] = ([deleted_item("a1")], "d2")

        await sync(connector)

        assert "a1" not in stored(db)
        assert sent(connector, "Created by filter leaves out were removed") == [], (
            "a deleted file was counted as one the filter leaves out"
        )

    async def test_not_in_unmatched_then_in_with_the_same_entry_is_told_again_with_the_in_wording(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, "dave@contoso.com", operator="not_in")
        await sync(connector)
        set_filter(connector, "dave@contoso.com")
        await sync(connector)
        notices = sent(connector, "were not found")
        assert len(notices) == 2 and "removes nothing" in notices[1]["message"]
