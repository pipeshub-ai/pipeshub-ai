"""SharePoint Online's folder filter (``folder_ids``, Not in), driven over fake Microsoft 365 services.

The connector, the Graph SDK and the shared folder-ID scope are real. Graph and SharePoint REST are answered by the
stub; the records, the sync points and the key-value store are in-memory fakes. The library holds:

    root
    ├── Keep/          (k)   keep.pdf (k1)
    ├── Excluded/      (x)   x1.pdf (x1), Sub/ (y) with y1.pdf (y1)
    └── top.pdf        (t1)

Delta answers without ``parentReference.path``, as Graph's delta does; a read of one item carries it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any
from unittest.mock import AsyncMock

import httpx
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
    delta_path,
    delta_url,
    drive_path,
    drive_payload,
    file_item,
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
from app.connectors.core.registry.folder_id_scope import (
    FolderIdScope,
    FolderIdScoped,
    ScopeOutcome,
)
from app.connectors.sources.microsoft.sharepoint_online.connector import (
    SharePointConnector,
)
from app.connectors.sources.microsoft.sharepoint_online.folder_scope import (
    matched_as_placed,
)
from app.connectors.sources.microsoft.sharepoint_online.sync_health import (
    SharePointSyncIncomplete,
)
from app.models.entities import RecordGroup, RecordGroupType, SharePointPageRecord
from tests.unit.connectors.core.folder_id_world import reindex_service, serve_batches

ROOT = ROOT_ITEM_ID
ROOT_RECORD = f"{DRIVE_ID}:root:{ROOT}"
EXCLUDED = f"{DRIVE_ID}:x"
MARK = f"/services/connectors/{CONNECTOR_ID}/folder_id_scope/folder_ids"
NOT_FOUND_TOLD = f"/services/connectors/{CONNECTOR_ID}/sharepoint/folder_filter_not_found"
SITE_REST = "/sites/eng/_api/web"
PAGES = f"/v1.0/sites/{SITE_ID}/pages"
GROUPS_DELTA = "/v1.0/groups/delta"
MODES = ["folder", "record_group", "status", "stage_by_field", "stage_by_state", "requeue"]
UNDER_EXCLUDED = {"x", "x1", "y", "y1"}


def folder(item_id: str, name: str, parent: str = ROOT, *, children: int = 1) -> dict[str, Any]:
    return {
        "id": item_id, "name": name, "eTag": f"e-{item_id}", "size": 0, "webUrl": f"{SITE_URL}/Documents/{name}",
        "createdDateTime": CREATED, "lastModifiedDateTime": MODIFIED, "folder": {"childCount": children},
        "parentReference": {"driveId": DRIVE_ID, "id": parent},
    }


def file(item_id: str, name: str, parent: str = ROOT, *, etag: str = "e1") -> dict[str, Any]:
    item = file_item(item_id, name, etag=etag, parent_id=parent)
    del item["parentReference"]["path"]
    return item


def read_of(item: dict[str, Any], path: str = "") -> dict[str, Any]:
    """What a read of one item answers: the delta's item, with the path of its parent in the library."""
    return {**item, "parentReference": {**item["parentReference"], "path": f"/drives/{DRIVE_ID}/root:{path}"}}


TREE = {
    "k": (folder("k", "Keep"), ""), "k1": (file("k1", "keep.pdf", "k"), "/Keep"),
    "x": (folder("x", "Excluded", children=2), ""), "x1": (file("x1", "x1.pdf", "x"), "/Excluded"),
    "y": (folder("y", "Sub", "x"), "/Excluded"), "y1": (file("y1", "y1.pdf", "y"), "/Excluded/Sub"),
    "t1": (file("t1", "top.pdf"), ""),
}


class Library:
    """The library's delta: a full listing without a token, the changes after one; reads of its items; and the
    children of each folder served, as ``items`` holds them now, ``children_page`` to a page."""

    def __init__(self, api: Any) -> None:  # noqa: ANN401
        self.api = api
        self.items = {item_id: item for item_id, (item, _) in TREE.items()}
        self.changes: dict[str, tuple[list[dict[str, Any]], str]] = {}
        self.children_page = 200
        api.on("GET", delta_path(), self._delta)
        for item_id, (item, path) in TREE.items():
            self.serve(item_id, read_of(item, path))
        self.serve(ROOT, root_item())

    def serve(self, item_id: str, answer: object) -> None:
        self.api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/{item_id}", answer)
        if item_id == ROOT or (isinstance(answer, dict) and "folder" in answer):
            self.api.on("GET", self.children_path(item_id), lambda request, i=item_id: self._children(i, request))

    @staticmethod
    def children_path(item_id: str) -> str:
        return f"/v1.0/drives/{DRIVE_ID}/items/{item_id}/children"

    def path_of(self, item_id: str) -> str:
        names: list[str] = []
        while item_id in self.items:
            names.insert(0, self.items[item_id]["name"])
            item_id = self.items[item_id]["parentReference"]["id"]
        return "".join(f"/{name}" for name in names)

    def _children(self, folder_id: str, request: httpx.Request) -> httpx.Response:
        children = [read_of(item, self.path_of(folder_id)) for item in self.items.values()
                    if item["parentReference"]["id"] == folder_id]
        start = int(self.api.query(request).get("$skiptoken") or 0)
        end = start + self.children_page
        more = f"{GRAPH}/drives/{DRIVE_ID}/items/{folder_id}/children?$skiptoken={end}" if end < len(children) else None
        return json_response(page(children[start:end], next_link=more))

    def listings(self, item_id: str) -> int:
        return len(self.api.calls("GET", self.children_path(item_id)))

    def _delta(self, request: httpx.Request) -> httpx.Response:
        token = self.api.query(request).get("token")
        if token is None:
            return json_response(page([root_item(), *self.items.values()], delta_link=delta_url("d1")))
        answer = self.changes.get(token, ([], token))
        if isinstance(answer, httpx.Response):
            return answer
        items, after = answer
        if after.startswith("next-"):
            return json_response(page(items, next_link=delta_url(after)))
        return json_response(page(items, delta_link=delta_url(after)))

    def reads(self, item_id: str) -> int:
        return len(self.api.calls("GET", f"/v1.0/drives/{DRIVE_ID}/items/{item_id}"))


def serve_site(api: Any) -> None:  # noqa: ANN401
    """Every route a sync of the one site reads, besides its library's delta and items."""
    rest = {"d": {"results": []}}
    api.on("GET", "/v1.0/users", page([{"id": "u1", "displayName": "Ana", "mail": "ana@contoso.com",
                                         "accountEnabled": True}], count=1))
    api.on("GET", GROUPS_DELTA, page([], delta_link=f"{GRAPH}/groups/delta?$deltatoken=D1"))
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
    """The repeat backoff of notices is one dict for the whole process: each test starts with none sent."""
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


def set_filter(connector: SharePointConnector, *values: str, operator: str = "not_in", **other: dict) -> None:
    sync_values: dict[str, Any] = dict(other)
    if values or operator != "not_in":
        sync_values["folder_ids"] = {"operator": operator, "type": "list", "value": list(values)}
    connector.config_service.config["filters"] = {"sync": {"values": sync_values}}


def stored(db: Any) -> set[str]:  # noqa: ANN401
    return {record.external_record_id for record in db.records.values()}


def token(checkpoints: Any) -> str | None:  # noqa: ANN401
    link = (checkpoints.values_for(f"{SITE_ID}/{DRIVE_ID}") or {}).get("deltaLink")
    return link.rsplit("token=", 1)[-1] if link else None


def sent(connector: SharePointConnector, title_part: str) -> list[dict[str, Any]]:
    return [n for n in connector._notification_service.sent if title_part in str(n.get("title"))]


async def notices_delivered(connector: SharePointConnector) -> None:
    """Wait for the notices a run handed off: ``BaseConnector.notify`` publishes each in a task of its own."""
    pending = list(connector._background_tasks)
    if pending:
        await asyncio.gather(*pending)


async def sync(connector: SharePointConnector, *, full: bool = False) -> None:
    """One run, and the notices it sent; a full one starts with no sync point, as the platform's full sync does."""
    if full:
        connector.drive_delta_sync_point.data_store_provider.sync_points.clear()
    try:
        await connector.run_sync()
    finally:
        await notices_delivered(connector)


# ---- exclude -------------------------------------------------------------------------------------------------


class TestExclude:
    async def test_an_excluded_folder_leaves_nothing_under_it_and_the_rest_as_without_the_filter(
        self, api: Any, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        from ms_graph_fakes import FakeCheckpointStore, FakeRecordsDb

        plain_db, plain_points = FakeRecordsDb(), FakeCheckpointStore()
        plain = await ready_connector(api, plain_db, plain_points)
        await sync(plain)
        filtered = await ready_connector(api, db, checkpoints)
        set_filter(filtered, EXCLUDED)
        api.requests.clear()

        await sync(filtered)

        assert stored(db) == stored(plain_db) - UNDER_EXCLUDED
        assert stored(db) == {ROOT_RECORD, "k", "k1", "t1"}
        for external_id in stored(db):
            kept, plain_record = db.records[external_id], plain_db.records[external_id]
            assert (kept.record_name, kept.parent_external_record_id, kept.inherit_permissions) == (
                plain_record.record_name, plain_record.parent_external_record_id, plain_record.inherit_permissions)
            assert db.record_permissions[external_id] == plain_db.record_permissions[external_id]
        # Only the excluded folder itself is read, once, to check it exists; nothing under it is.
        assert [library.reads(i) for i in ("x", "x1", "y", "y1")] == [1, 0, 0, 0]
        assert token(checkpoints) == "d1"

    async def test_a_config_that_cannot_be_read_stops_the_sync_before_anything_is_written(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        connector.config_service.config = None

        with pytest.raises(FilterSettingsUnavailableError):
            await sync(connector)

        assert db.records == {}

    async def test_a_page_is_never_left_out(self, connector: SharePointConnector, api: Any, db: Any) -> None:  # noqa: ANN401
        api.on("GET", PAGES, page([{"id": "pg1", "name": "home.aspx", "title": "Home", "eTag": "pe1",
                                    "webUrl": f"{SITE_URL}/SitePages/home.aspx", "createdDateTime": CREATED,
                                    "lastModifiedDateTime": MODIFIED, "createdBy": {"user": {"displayName": "Ana"}}}]))
        await sync(connector)
        assert "pg1" in stored(db)
        set_filter(connector, EXCLUDED)

        await sync(connector, full=True)

        assert "pg1" in stored(db)
        assert isinstance(db.records["pg1"], SharePointPageRecord)
        place = (await connector.folder_ancestry([db.records["pg1"]]))[db.records["pg1"].id]
        assert connector.folder_scope(connector.sync_filters).outcome(place) is ScopeOutcome.KEEP


# ---- placement -------------------------------------------------------------------------------------------------


class TestPlacement:
    async def test_items_deep_in_an_excluded_folder_are_placed_with_one_read_per_folder_known_nowhere(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        z = folder("z", "Deep", "y")
        library.serve("z", read_of(z, "/Excluded/Sub"))
        # Only the new files are reported: z, y and x are in no listing of this run and none is stored.
        library.changes["d1"] = ([file("z1", "z1.pdf", "z"), file("z2", "z2.pdf", "z")], "d2")

        await sync(connector)

        assert not {"z", "z1", "z2"} & stored(db)
        assert (library.reads("z"), library.reads("y")) == (1, 1), "one read for each folder known nowhere"
        assert library.reads("x") == 2, "the excluded folder is read once a run, to check it exists, never to walk"
        assert token(checkpoints) == "d2"

    @pytest.mark.timeout(240)  # a 2,000-item library; well over the shard's 60 s under coverage on CI runners
    async def test_a_large_change_reads_each_folder_known_nowhere_once(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        changes = []
        for i in range(100):
            library.serve(f"u{i}", read_of(folder(f"u{i}", f"U{i}", "k"), "/Keep"))
            changes += [file(f"u{i}-{j}", f"f{j}.pdf", f"u{i}") for j in range(10)]
        library.changes["d1"] = (changes, "d2")

        await sync(connector)

        assert [library.reads(f"u{i}") for i in range(100)] == [1] * 100
        assert {f"u{i}-{j}" for i in range(100) for j in range(10)} <= stored(db)
        assert token(checkpoints) == "d2"

    @pytest.mark.timeout(240)  # a 2,000-item library; well over the shard's 60 s under coverage on CI runners
    @pytest.mark.parametrize("new_items", [1, 50])
    async def test_a_new_folder_costs_what_is_in_it_not_the_library(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any, new_items: int,  # noqa: ANN401
    ) -> None:
        """In a library of 2,000 files, a folder with ``new_items`` files appears: the run after it processes those,
        as it would without a filter, and lists the new folder alone."""
        for i in range(2000):
            library.items[f"b{i}"] = file(f"b{i}", f"bulk{i}.pdf", "k")
        set_filter(connector, EXCLUDED)
        await sync(connector)
        new = folder("n", "New", "k", children=new_items)
        library.items["n"] = new
        library.serve("n", read_of(new, "/Keep"))
        for i in range(new_items):
            library.items[f"n{i}"] = file(f"n{i}", f"n{i}.pdf", "n")
        library.changes["d1"] = ([new], "d2")
        library.api.requests.clear()

        await sync(connector)

        assert connector.stats["items_processed"] == new_items + 1
        assert {"n", *(f"n{i}" for i in range(new_items))} <= stored(db)
        assert token(checkpoints) == "d2", "the library is not listed in full"
        assert library.listings("n") == 1
        assert not [r for r in library.api.graph_calls() if "/delta" in r.url.path and "token" not in str(r.url)]

    async def test_a_deleted_file_whose_folder_is_known_nowhere_is_removed_and_the_token_moves(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """A deletion is never placed: its folder may be gone too (404) and not stored."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        del db.records["k"]
        library.serve("k", graph_error(404, "itemNotFound"))
        gone = {**file("k1", "keep.pdf", "k"), "deleted": {"state": "deleted"}}
        library.changes["d1"] = ([gone], "d2")

        await sync(connector)

        assert "k1" not in stored(db)
        assert token(checkpoints) == "d2"

    async def test_a_change_under_a_stored_folder_is_placed_without_a_read(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        library.changes["d1"] = ([file("k1", "keep-v2.pdf", "k", etag="e2")], "d2")

        await sync(connector)

        assert db.records["k1"].record_name == "keep-v2.pdf"
        assert library.reads("k") == 0, "a folder delta did not list has not moved since it was stored"

    async def test_a_notebook_listed_in_the_run_places_what_is_in_it_without_a_read(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        notebook = {**folder("nb", "Notes", "k"), "package": {"type": "oneNote"}}
        del notebook["folder"]
        library.items["nb"] = notebook
        library.items["nb1"] = file("nb1", "Section.one", "nb")
        set_filter(connector, EXCLUDED)

        await sync(connector)

        assert "nb1" in stored(db)
        assert library.reads("nb") == 0, "delta listed the notebook in this run"

    async def test_a_cycle_in_the_folders_read_is_never_in_scope(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        library.changes["d1"] = ([folder("a", "A", "b"), folder("b", "B", "a"), file("f", "f.pdf", "a")], "d2")

        with pytest.raises(SharePointSyncIncomplete):
            await sync(connector)

        assert not {"a", "b", "f"} & stored(db)

    async def test_a_folder_known_nowhere_that_is_in_scope_is_read_once_and_its_item_written(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        del db.records["k"]
        library.changes["d1"] = ([file("k1", "keep-v2.pdf", "k", etag="e2"), file("k2", "new.pdf", "k")], "d2")

        await sync(connector)

        assert {"k1", "k2"} <= stored(db)
        assert db.records["k1"].record_name == "keep-v2.pdf"
        assert library.reads("k") == 1

    async def test_an_item_whose_folders_cannot_be_read_is_never_written_and_the_token_holds(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        library.serve("z", graph_error(403, "accessDenied"))
        library.changes["d1"] = ([file("z1", "z1.pdf", "z"), file("z2", "z2.pdf", "z")], "d2")

        with pytest.raises(SharePointSyncIncomplete):
            await sync(connector)

        assert not {"z1", "z2"} & stored(db), "an item that cannot be placed is never taken as in scope"
        assert library.reads("z") == 1, "a failed read is kept for the run too"
        assert token(checkpoints) == "d1", "the next run reads those items again"

        z = folder("z", "Notes", "k")
        library.serve("z", read_of(z, "/Keep"))
        await sync(connector)
        assert {"z1", "z2"} <= stored(db)
        assert token(checkpoints) == "d2"

    async def test_the_usual_change_deep_in_scope_costs_no_listing(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """A file changed nine folders down: delta reports it and every folder above it. Nothing is listed."""
        deep = deep_folders(library)
        set_filter(connector, EXCLUDED)
        await sync(connector)
        changed = {**file("l9f", "l9.pdf", "l9"), "eTag": "e2"}
        library.changes["d1"] = (
            [folder("k", "Keep"), *[folder(f"l{n}", f"L{n}", "k" if n == 1 else f"l{n - 1}", children=2)
                                    for n in range(1, DEPTH + 1)], changed], "d2")

        await sync(connector)

        assert [library.listings(i) for i in ["k", *deep]] == [0] * (DEPTH + 1)
        assert [library.reads(i) for i in deep] == [0] * DEPTH, "the store places them: no source read"
        assert token(checkpoints) == "d2"

    @pytest.mark.parametrize("variant", ["root-record-gone", "bare-root-and-no-root-record", "root-record-upper"])
    async def test_a_folder_at_the_root_costs_at_most_one_listing_and_loses_nothing(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any, variant: str,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        if variant == "root-record-gone":
            db.records.pop(ROOT_RECORD)
        elif variant == "bare-root-and-no-root-record":
            db.records.pop(ROOT_RECORD)
            db.records["k"].parent_external_record_id = ROOT
        else:
            db.records["k"].parent_external_record_id = f"{DRIVE_ID}:root:{ROOT.upper()}"
        library.changes["d1"] = ([folder("k", "Keep")], "d2")

        await sync(connector)

        assert library.listings("k") <= (1 if variant == "root-record-upper" else 0)
        assert {"k", "k1"} <= stored(db)
        assert token(checkpoints) == "d2"


# ---- a value that is not found -----------------------------------------------------------------------------------


class TestHeld:
    @pytest.mark.parametrize("entry", [f"{DRIVE_ID}:missing", "Excluded", f"{DRIVE_ID}:t1"])
    async def test_an_entry_that_is_not_found_removes_nothing_and_the_admin_is_told_once(
        self, connector: SharePointConnector, api: Any, library: Library, db: Any, checkpoints: Any, entry: str,  # noqa: ANN401
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A folder that is not there, a value that is not an ID, and a file's ID."""
        library.serve("missing", graph_error(404, "itemNotFound"))
        await sync(connector)
        set_filter(connector, EXCLUDED, entry)
        library.items["x2"] = file("x2", "x2.pdf", "x")

        await sync(connector, full=True)

        assert UNDER_EXCLUDED <= stored(db), "nothing is removed while an entry is not found"
        assert "x2" not in stored(db), "new content in a folder found is still left out"
        assert MARK not in connector.config_service.values, "the filter is not applied"
        told = sent(connector, "were not found")
        assert len(told) == 1 and "entry 2" in told[0]["message"]

        await sync(connector)
        assert len(sent(connector, "were not found")) == 1, "told once"
        # A new instance after a restart: the process's memory of the notices sent is gone too.
        monkeypatch.setattr(BaseConnector, "_notification_cache", {})
        fresh = SharePointConnector(logging.getLogger("test.sharepoint"), db, checkpoints, connector.config_service,
                                    CONNECTOR_ID, "team", "creator-1")
        fresh._notification_service = connector._notification_service
        assert await fresh.init() is True
        await sync(fresh)
        assert len(sent(connector, "were not found")) == 1, "told once, whatever the instance"

        set_filter(connector, EXCLUDED)
        await sync(connector, full=True)
        assert not UNDER_EXCLUDED & stored(db)
        removed = sent(connector, "was removed")
        assert len(removed) == 1 and removed[0]["message"].startswith("4 item(s)")

    async def test_an_entry_that_cannot_be_read_holds_without_a_notice_and_the_run_says_so(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        await sync(connector)
        set_filter(connector, EXCLUDED)
        library.serve("x", graph_error(403, "accessDenied"))

        with pytest.raises(SharePointSyncIncomplete):
            await sync(connector, full=True)

        assert UNDER_EXCLUDED - {"x"} <= stored(db)
        assert sent(connector, "were not found") == []
        assert MARK not in connector.config_service.values

    @pytest.mark.parametrize("status", [403, 500])
    async def test_a_move_into_an_excluded_folder_in_a_held_run_goes_once_the_filter_applies_again(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any, status: int,  # noqa: ANN401
    ) -> None:
        """The filter was applied; one run cannot read the entry, so it holds and writes Keep where delta reports it,
        under Excluded. The hold clears the applied mark, so the next run that reads the entry removes Keep."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        assert connector.config_service.values[MARK]["applied"] is not None
        library.serve("x", graph_error(status, "accessDenied" if status == 403 else "generalException"))
        library.changes["d1"] = ([folder("k", "Keep", "x")], "d2")

        with pytest.raises(SharePointSyncIncomplete):
            await sync(connector)
        assert {"k", "k1"} <= stored(db), "a held run removes nothing"
        assert connector.config_service.values[MARK] == {"applied": None}
        assert token(checkpoints) == "d2"

        library.serve("x", read_of(*TREE["x"]))
        await sync(connector)

        assert not {"k", "k1"} & stored(db)
        assert connector.config_service.values[MARK] == {
            "applied": connector.folder_scope(connector.sync_filters).key()}

    async def test_a_held_run_that_cannot_clear_the_mark_writes_nothing(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        library.serve("x", graph_error(403, "accessDenied"))
        library.changes["d1"] = ([folder("k", "Keep", "x")], "d2")
        batches = len(db.record_batches)

        async def refuse(path: str, value: object, **_: object) -> bool:
            return False

        connector.config_service.set_config = refuse
        with pytest.raises(FilterSettingsUnavailableError):
            await sync(connector)
        assert len(db.record_batches) == batches and db.records["k"].parent_external_record_id == ROOT_RECORD

    async def test_an_entry_graph_refuses_as_no_id_is_not_found_and_the_run_is_complete(
        self, connector: SharePointConnector, api: Any, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """Text shaped like an ID (Q1:2026) that Graph answers 400 for names no folder: held and told, not unread."""
        api.on("GET", "/v1.0/drives/Q1/items/2026", graph_error(400, "invalidRequest"))
        set_filter(connector, EXCLUDED, "Q1:2026")

        await sync(connector)

        assert len(sent(connector, "were not found")) == 1
        assert MARK not in connector.config_service.values

    async def test_an_entry_typed_in_another_letter_case_is_the_folder_graph_reads(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """Graph may read an item by an id typed in another case; delta reports Graph's own: the two still match."""
        await sync(connector)
        typed = f"{DRIVE_ID.upper()}:X"
        library.api.on("GET", f"/v1.0/drives/{DRIVE_ID.upper()}/items/X", read_of(*TREE["x"]))
        set_filter(connector, typed)

        await sync(connector, full=True)

        assert not UNDER_EXCLUDED & stored(db)
        assert sent(connector, "were not found") == []

    async def test_an_entry_graph_reads_as_another_item_is_not_found(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """'root' is an alias Graph reads the library's root by: no item delta lists has it as its id."""
        await sync(connector)
        library.api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/root", root_item())
        set_filter(connector, EXCLUDED, f"{DRIVE_ID}:root")

        await sync(connector, full=True)

        assert UNDER_EXCLUDED <= stored(db), "held: nothing is removed"
        told = sent(connector, "were not found")
        assert len(told) == 1 and "entry 2" in told[0]["message"]

    async def test_while_held_a_stored_record_under_a_folder_found_is_kept_up_to_date(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        await sync(connector)
        set_filter(connector, EXCLUDED, "not-an-id")
        library.changes["d1"] = ([file("x1", "x1-v2.pdf", "x", etag="e2"), file("x3", "x3.pdf", "x")], "d2")

        await sync(connector)

        assert db.records["x1"].record_name == "x1-v2.pdf"
        assert "x3" not in stored(db)
        assert connector.full_sync_coverage().complete, "everything stored was written: nothing must stay linked"

    async def test_while_held_an_unlisted_record_under_an_excluded_folder_is_not_removed(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """A held full listing removes nothing, the probe of what it did not list included."""
        await sync(connector)
        set_filter(connector, EXCLUDED, "not-an-id")
        x1 = db.records["x1"].id
        del library.items["x1"]  # Graph still has it (a read answers it), but the listing leaves it out

        await sync(connector, full=True)

        assert "x1" in stored(db), "nothing is removed while an entry is not found"
        assert x1 in set(db.kept_records), "noted kept: the platform's unlink would cut it off from everyone"


# ---- moves --------------------------------------------------------------------------------------------------------


class TestMoves:
    async def test_a_folder_moved_into_an_excluded_folder_goes_with_what_is_under_it_in_one_run(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        ids = {i: db.records[i].id for i in ("k", "k1", "t1")}
        db.on_records_deleted_cascade = AsyncMock(side_effect=AssertionError("a per-item cascade delete"))
        library.changes["d1"] = ([folder("k", "Keep", "x"), file("t1", "top.pdf", "x")], "d2")

        await sync(connector)

        assert not {"k", "k1", "t1"} & stored(db)
        assert db.deleted.index(ids["k1"]) < db.deleted.index(ids["k"]), "what is in a folder goes before it"
        assert token(checkpoints) == "d2"

    async def test_a_removal_that_is_not_complete_drops_the_token_and_the_next_run_finishes_it(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        k1 = db.records["k1"].id
        delete = db.on_record_deleted
        refused: list[str] = []

        async def refuse_once(record_id: str, **kwargs: object) -> None:
            if record_id == k1 and not refused:
                refused.append(record_id)
                raise RuntimeError("store refused the delete")
            await delete(record_id, **kwargs)

        db.on_record_deleted = refuse_once
        add_item(library, folder("k", "Keep", "x"), "/Excluded")
        library.changes["d1"] = ([folder("k", "Keep", "x")], "d2")

        with pytest.raises(SharePointSyncIncomplete, match="folder filter leaves out"):
            await sync(connector)
        assert {"k", "k1"} <= stored(db)
        assert token(checkpoints) is None, "the next run lists the library in full"

        await sync(connector)
        assert not {"k", "k1"} & stored(db)
        assert token(checkpoints) == "d1"

    async def test_a_folder_moved_out_of_an_excluded_folder_is_complete_after_one_run(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Delta reports the folder alone: what is in it is listed from its children, and written before it."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        moved = folder("y", "Sub")
        library.items["y"] = moved
        library.serve("y", read_of(moved))
        library.changes["d1"] = ([moved], "d2")

        await sync(connector)

        assert {"y", "y1"} <= stored(db)
        assert not {"x", "x1"} & stored(db)
        assert token(checkpoints) == "d2", "the library is not listed again"
        assert library.listings("y") == 1
        batches = [{record.external_record_id for record in batch} for batch in db.record_batches]
        assert next(i for i, b in enumerate(batches) if "y1" in b) < next(i for i, b in enumerate(batches) if "y" in b)

    async def test_a_folder_moved_out_is_listed_again_when_the_run_stops_before_writing_it(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        moved = folder("y", "Sub")
        library.items["y"] = moved
        library.serve("y", read_of(moved))
        library.changes["d1"] = ([moved], "d2")
        write = db.on_new_records

        async def refuse_the_folder(records_with_permissions: list, **kwargs: object) -> None:
            if any(record.external_record_id == "y" for record, _ in records_with_permissions):
                raise RuntimeError("store refused the write")
            await write(records_with_permissions, **kwargs)

        db.on_new_records = refuse_the_folder
        with pytest.raises(SharePointSyncIncomplete):
            await sync(connector)
        assert "y1" in stored(db) and "y" not in stored(db), "what is under it is stored first"
        assert token(checkpoints) == "d1"

        db.on_new_records = write
        await sync(connector)
        assert {"y", "y1"} <= stored(db)
        assert library.listings("y") == 2
        assert token(checkpoints) == "d2"

    @pytest.mark.parametrize("stored_parent", [None, ROOT_RECORD], ids=["no-parent", "a-parent-in-scope"])
    async def test_a_folder_stored_only_as_a_stand_in_is_listed(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
        stored_parent: str | None,
    ) -> None:
        """Something under it was written first, so a placeholder stands for it: what else is in it may not be. That
        holds wherever the stand-in is stored, also under a parent the store places in scope."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        moved = folder("y", "Sub")
        library.items["y"] = moved
        library.serve("y", read_of(moved))
        stand_in = db.records["k"].model_copy(update={
            "id": "rec-y", "external_record_id": "y", "record_name": "y", "is_placeholder": True,
            "parent_external_record_id": stored_parent, "external_revision_id": None,
        })
        db.records["y"] = stand_in
        library.changes["d1"] = ([moved], "d2")

        await sync(connector)

        assert "y1" in stored(db)
        assert db.records["y"].is_placeholder is False
        assert token(checkpoints) == "d2"

    async def test_a_folder_back_from_the_trash_is_listed_and_what_was_in_it_comes_back(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Keep and keep.pdf went to the trash; Keep is restored where it was, and delta reports Keep alone. It is in
        scope where it is stored too, but its stored record is in the trash: it is listed, and keep.pdf comes back."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        db.records["k"].is_deleted = True
        del db.records["k1"]
        library.changes["d1"] = ([library.items["k"]], "d2")

        await sync(connector)

        assert "k1" in stored(db)
        assert token(checkpoints) == "d2"

    @pytest.mark.parametrize("status", [403, 500])
    async def test_a_folder_whose_children_cannot_be_listed_is_listed_with_its_library_next_run(
        self, connector: SharePointConnector, api: Any, library: Library, db: Any, checkpoints: Any, status: int,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        moved = folder("y", "Sub")
        library.items["y"] = moved
        library.serve("y", read_of(moved))
        api.on("GET", Library.children_path("y"), graph_error(status, "accessDenied" if status == 403 else "generalException"))
        library.changes["d1"] = ([moved], "d2")

        # What is under y is missing until the next run: the run says it is not complete.
        with pytest.raises(SharePointSyncIncomplete):
            await sync(connector)
        assert "y" in stored(db) and "y1" not in stored(db)
        assert checkpoints.values_for(f"{SITE_ID}/{DRIVE_ID}") is None, "the library is listed in full next"

        await sync(connector)
        assert {"y", "y1"} <= stored(db)
        assert token(checkpoints) == "d1"

    async def test_something_under_a_new_folder_that_cannot_be_written_leaves_the_folder_for_the_next_run(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        moved = folder("y", "Sub", children=2)
        library.items["y"] = moved
        library.serve("y", read_of(moved))
        library.items["y2"] = file("y2", "y2.pdf", "y")
        library.changes["d1"] = ([moved], "d2")
        process = connector._process_drive_item

        async def fail_y2(item: Any, *args: object, **kwargs: object) -> Any:  # noqa: ANN401
            if item.id == "y2":
                raise RuntimeError("cannot be mapped")
            return await process(item, *args, **kwargs)

        connector._process_drive_item = fail_y2
        with pytest.raises(SharePointSyncIncomplete):
            await sync(connector)
        assert "y" not in stored(db), "written only once all that is under it is"
        assert token(checkpoints) == "d1"

        connector._process_drive_item = process
        await sync(connector)
        assert {"y", "y1", "y2"} <= stored(db)
        assert token(checkpoints) == "d2"

    async def test_a_new_folder_is_listed_folder_by_folder_and_an_excluded_one_in_it_is_not(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """A tree moved out of an excluded folder: every folder in it is listed, page by page, but one the filter
        leaves out is neither written nor listed."""
        library.children_page = 2
        moved = folder("m", "Moved", "x", children=3)
        tree = {
            "m": (moved, "/Excluded"), "m1": (file("m1", "m1.pdf", "m"), "/Excluded/Moved"),
            "m2": (file("m2", "m2.pdf", "m"), "/Excluded/Moved"),
            "n": (folder("n", "Nested", "m", children=2), "/Excluded/Moved"),
            "n1": (file("n1", "n1.pdf", "n"), "/Excluded/Moved/Nested"),
            "o": (folder("o", "Out", "n"), "/Excluded/Moved/Nested"),
            "o1": (file("o1", "o1.pdf", "o"), "/Excluded/Moved/Nested/Out"),
        }
        for item_id, (item, path) in tree.items():
            library.items[item_id] = item
            library.serve(item_id, read_of(item, path))
        set_filter(connector, EXCLUDED, f"{DRIVE_ID}:o")
        await sync(connector)
        assert not set(tree) & stored(db)
        moved = folder("m", "Moved", children=3)
        library.items["m"] = moved
        library.serve("m", read_of(moved))
        library.changes["d1"] = ([moved], "d2")

        await sync(connector)

        assert {"m", "m1", "m2", "n", "n1"} <= stored(db)
        assert not {"o", "o1"} & stored(db)
        assert (library.listings("m"), library.listings("n"), library.listings("o")) == (2, 1, 0)
        assert token(checkpoints) == "d2"

    async def test_a_notebook_in_a_folder_moved_out_is_listed_with_it(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """A notebook (a package) is not written itself; its sections are, so it is listed too."""
        notebook = {**folder("nb", "Notes", "y"), "package": {"type": "oneNote"}}
        del notebook["folder"]
        library.items["nb"] = notebook
        library.serve("nb", read_of(notebook, "/Excluded/Sub"))
        library.api.on("GET", Library.children_path("nb"), lambda request: library._children("nb", request))
        library.items["nb1"] = file("nb1", "Section.one", "nb")
        set_filter(connector, EXCLUDED)
        await sync(connector)
        moved = folder("y", "Sub", children=2)
        library.items["y"] = moved
        library.serve("y", read_of(moved))
        library.changes["d1"] = ([moved], "d2")

        await sync(connector)

        assert {"y", "y1", "nb1"} <= stored(db)
        assert library.listings("nb") == 1

    async def test_what_delta_also_reports_is_written_once(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """A folder uploaded with its files: delta lists them too, before the folder and after it."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        new = folder("u", "Upload", "k", children=3)
        files = [file(f"u{i}", f"u{i}.pdf", "u") for i in range(3)]
        library.items["u"] = new
        library.serve("u", read_of(new, "/Keep"))
        for item in files:
            library.items[item["id"]] = item
        library.changes["d1"] = ([files[0], new, files[1], files[2]], "d2")
        batches = len(db.record_batches)

        await sync(connector)

        written = [record.external_record_id for batch in db.record_batches[batches:] for record in batch]
        assert sorted(written) == ["u", "u0", "u1", "u2"], "delta's later report of what the listing wrote is not"
        # written again: its eTag is the one listed, so only its grants are read and replaced.
        assert sorted(record.external_record_id for record, _ in db.permission_updates) == ["u1", "u2"]
        assert token(checkpoints) == "d2"

    async def test_without_a_folder_filter_a_new_folder_is_not_listed(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        await sync(connector)
        new = folder("u", "Upload", "k")
        library.items["u"] = new
        library.serve("u", read_of(new, "/Keep"))
        library.items["u0"] = file("u0", "u0.pdf", "u")
        library.changes["d1"] = ([new, file("u0", "u0.pdf", "u")], "d2")

        await sync(connector)

        assert {"u", "u0"} <= stored(db)
        assert library.listings("u") == 0
        assert token(checkpoints) == "d2"

    async def test_a_stored_file_changed_on_page_1_and_its_folder_moved_in_on_page_2(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        library.changes["d1"] = ([file("k1", "keep-v2.pdf", "k", etag="e2"), file("k9", "new.pdf", "k")], "next-p2")
        library.changes["next-p2"] = ([folder("k", "Keep", "x")], "d2")

        await sync(connector)

        assert not {"k", "k1", "k9"} & stored(db)
        assert token(checkpoints) == "d2"

    async def test_a_new_file_on_page_1_in_a_folder_moved_out_on_page_2(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        moved = folder("y", "Sub", children=2)
        library.items["y"] = moved
        library.serve("y", read_of(moved))
        library.items["y2"] = file("y2", "y2.pdf", "y")
        library.changes["d1"] = ([file("y2", "y2.pdf", "y")], "next-p2")
        library.changes["next-p2"] = ([moved], "d2")

        await sync(connector)

        assert {"y", "y1", "y2"} <= stored(db)
        assert not {"x", "x1"} & stored(db)
        assert token(checkpoints) == "d2"

    async def test_a_folder_moved_out_and_another_moved_in_on_one_page(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        out, into = folder("y", "Sub"), folder("k", "Keep", "x")
        library.items["y"], library.items["k"] = out, into
        library.serve("y", read_of(out))
        library.serve("k", read_of(into, "/Excluded"))
        library.changes["d1"] = ([out, into], "d2")

        await sync(connector)

        assert {"y", "y1"} <= stored(db)
        assert not {"k", "k1", "x", "x1"} & stored(db)

    async def test_a_folder_moved_in_and_back_out_in_one_delta_is_complete_after_it(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Page 1 removes Keep with keep.pdf; page 2 writes Keep again as new, so what is in it is listed."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        library.changes["d1"] = ([folder("k", "Keep", "x")], "next-p2")
        library.changes["next-p2"] = ([folder("k", "Keep")], "d2")

        await sync(connector)

        assert {"k", "k1"} <= stored(db)
        assert token(checkpoints) == "d2"

    async def test_the_excluded_folder_renamed_and_moved_under_a_kept_folder_stays_out(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        moved = folder("x", "Renamed", "k", children=2)
        library.items["x"] = moved
        library.serve("x", read_of(moved, "/Keep"))
        library.changes["d1"] = ([moved, file("x4", "x4.pdf", "x")], "d2")

        await sync(connector)
        await sync(connector, full=True)

        assert not (UNDER_EXCLUDED | {"x4"}) & stored(db)
        assert {"k", "k1", "t1"} <= stored(db)

    async def test_a_folder_moved_in_then_back_out_on_a_later_run_is_back_in_one_run(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        into = folder("k", "Keep", "x")
        library.items["k"] = into
        library.serve("k", read_of(into, "/Excluded"))
        library.changes["d1"] = ([into], "d2")
        await sync(connector)
        assert not {"k", "k1"} & stored(db)

        back = folder("k", "Keep")
        library.items["k"] = back
        library.serve("k", read_of(back))
        library.changes["d2"] = ([back], "d3")
        await sync(connector)

        assert {"k", "k1"} <= stored(db)
        assert token(checkpoints) == "d3"

    async def test_a_subfolder_moved_out_while_its_old_parent_moves_under_a_kept_folder(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        sub_out = folder("y", "Sub", "k")
        x_moved = folder("x", "Excluded", "k", children=1)
        library.items["y"], library.items["x"] = sub_out, x_moved
        library.serve("y", read_of(sub_out, "/Keep"))
        library.serve("x", read_of(x_moved, "/Keep"))
        library.changes["d1"] = ([x_moved, sub_out], "d2")

        await sync(connector)

        assert {"y", "y1"} <= stored(db)
        assert not {"x", "x1"} & stored(db)

    async def test_a_file_moved_out_of_a_folder_moved_in_keeps_its_record(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """The moves in scope are stored before the removal: the folder no longer holds what left it."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        k1 = db.records["k1"].id
        library.changes["d1"] = ([folder("k", "Keep", "x"), file("k1", "keep.pdf")], "d2")

        await sync(connector)

        assert "k" not in stored(db)
        assert db.records["k1"].id == k1, "kept, not removed and written again"
        assert db.records["k1"].parent_external_record_id == ROOT_RECORD

    async def test_a_renamed_folder_does_not_list_the_library_again(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        library.changes["d1"] = ([{**folder("k", "Kept"), "eTag": "e-k2"}], "d2")

        await sync(connector)

        assert db.records["k"].record_name == "Kept"
        assert token(checkpoints) == "d2"
        assert library.listings("k") == 0

    async def test_an_item_listed_twice_is_where_it_was_listed_last(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        library.changes["d1"] = ([file("t1", "top.pdf", "x"), file("t1", "top.pdf", "k", etag="e2")], "d2")

        await sync(connector)

        assert "t1" in stored(db)
        assert db.records["t1"].parent_external_record_id == "k"

    async def test_a_new_empty_folder_does_not_list_the_library_again(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        library.changes["d1"] = ([folder("e", "Empty", children=0)], "d2")
        library.serve("e", read_of(folder("e", "Empty", children=0)))

        await sync(connector)

        assert "e" in stored(db)
        assert token(checkpoints) == "d2"
        assert library.listings("e") == 0

    @pytest.mark.parametrize("failing", ["the-folder", "a-sibling-file"])
    async def test_what_a_half_failed_removal_took_is_synced_once_the_folder_is_back(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any, failing: str,  # noqa: ANN401
    ) -> None:
        """Keep's subtree goes contents first, then a delete fails. Keep, never rewritten, is still stored at the
        root; it is moved back there before the next run, and delta does not report keep.pdf again. The next run
        lists the library in full instead, so what went before the failure comes back."""
        add_item(library, file("k2", "k2.pdf", "k"), "/Keep")
        set_filter(connector, EXCLUDED)
        await sync(connector)
        assert {"k", "k1", "k2"} <= stored(db)
        refused = db.records["k"].id if failing == "the-folder" else db.records["k2"].id
        delete = db.on_record_deleted

        async def refuse(record_id: str, **kwargs: object) -> None:
            if record_id == refused:
                raise RuntimeError("store refused the delete")
            await delete(record_id, **kwargs)

        db.on_record_deleted = refuse
        add_item(library, folder("k", "Keep", "x", children=2), "/Excluded")
        library.changes["d1"] = ([folder("k", "Keep", "x", children=2)], "d2")
        with contextlib.suppress(SharePointSyncIncomplete):
            await sync(connector)
        assert {"k", "k1", "k2"} - stored(db), "something went before the failure"
        assert token(checkpoints) is None, "the next run lists the library in full"
        db.on_record_deleted = delete
        add_item(library, folder("k", "Keep", children=2), "")
        library.changes["d1"] = ([folder("k", "Keep", children=2)], "d2")

        await sync(connector)

        assert {"k", "k1", "k2"} <= stored(db)
        assert token(checkpoints) == "d1"

    async def test_a_complete_removal_then_the_folder_back_keeps_the_token(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        add_item(library, folder("k", "Keep", "x"), "/Excluded")
        library.changes["d1"] = ([folder("k", "Keep", "x")], "d2")
        await sync(connector)
        assert not {"k", "k1"} & stored(db)
        assert token(checkpoints) == "d2", "a complete removal lists nothing in full"
        add_item(library, folder("k", "Keep"), "")
        library.changes["d2"] = ([folder("k", "Keep")], "d3")

        await sync(connector)

        assert {"k", "k1"} <= stored(db)
        assert token(checkpoints) == "d3"


# ---- a filter change ------------------------------------------------------------------------------------------


class TestFilterChange:
    async def test_the_full_listing_after_a_change_removes_what_is_now_excluded_and_tells_the_admin(
        self, connector: SharePointConnector, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        await sync(connector)
        assert UNDER_EXCLUDED <= stored(db)
        set_filter(connector, EXCLUDED)

        await sync(connector, full=True)

        assert stored(db) == {ROOT_RECORD, "k", "k1", "t1"}
        assert connector.config_service.values[MARK] == {"applied": connector.folder_scope(connector.sync_filters).key()}
        removed = sent(connector, "was removed")
        assert len(removed) == 1 and removed[0]["message"].startswith("4 item(s)")

    async def test_a_change_read_by_an_incremental_run_is_applied_by_the_whole_pass(
        self, connector: SharePointConnector, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        await sync(connector)
        set_filter(connector, EXCLUDED)

        await sync(connector)

        assert not UNDER_EXCLUDED & stored(db)
        writes = len(connector.config_service.writes)
        await sync(connector)
        assert len(connector.config_service.writes) == writes, "applied once for each change of the filter"
        assert len(sent(connector, "was removed")) == 1

    async def test_a_cleared_filter_is_applied_too_so_excluding_again_removes_again(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        set_filter(connector)
        db.full_sync_running = lambda connector_id: True
        await sync(connector, full=True)
        assert UNDER_EXCLUDED <= stored(db)
        db.full_sync_running = lambda connector_id: False
        set_filter(connector, EXCLUDED)

        await sync(connector)

        assert not UNDER_EXCLUDED & stored(db)

    async def test_a_run_that_could_not_read_a_part_removes_nothing_by_stored_places(
        self, connector: SharePointConnector, api: Any, db: Any,  # noqa: ANN401
    ) -> None:
        await sync(connector)
        set_filter(connector, EXCLUDED)
        api.on("GET", PAGES, graph_error(403, "accessDenied"))

        with pytest.raises(SharePointSyncIncomplete):
            await sync(connector)
        assert UNDER_EXCLUDED <= stored(db), "a record of a part not read may have moved since it was stored"

        api.on("GET", PAGES, page([]))
        await sync(connector)
        assert not UNDER_EXCLUDED & stored(db)

    async def test_an_unlisted_record_in_an_excluded_folder_is_not_noted_kept(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        await sync(connector)
        set_filter(connector, EXCLUDED)
        unlisted = {db.records["x"].id, db.records["x1"].id}
        # Graph still has both, but the listing leaves them out: the probe of each decides.
        del library.items["x"], library.items["x1"]

        await sync(connector, full=True)

        assert not unlisted & set(db.kept_records), "out of the folder scope: not noted kept"
        assert not {"x", "x1"} & stored(db), "and removed by the whole pass"

    async def test_without_a_folder_filter_an_incremental_run_reads_and_writes_no_mark(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        await sync(connector)
        await sync(connector)
        assert connector.config_service.writes == []


# ---- reindex -------------------------------------------------------------------------------------------------------


async def reindexed_world(connector: SharePointConnector, db: Any, *, applied: bool = True) -> None:  # noqa: ANN401
    """Everything synced before the filter, then the filter saved; ``applied``: a sync applied it since."""
    await sync(connector)
    for record in db.records.values():
        record.org_id, record.indexing_status = db.org_id, ProgressStatus.QUEUED.value
    set_filter(connector, EXCLUDED)
    if applied:
        connector.config_service.values[MARK] = {"applied": FolderIdScope(frozenset({EXCLUDED}), exclude=True).key()}
    # What an instance holds in a process that has not synced since: no filters.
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
        record_id=db.records["k"].id if mode == "folder" else None,
        record_group_id="rg1" if mode == "record_group" else None,
        depth=-1 if mode in ("folder", "record_group") else 0, user_key=None,
        status_filters=[ProgressStatus.QUEUED.value],
        stages={"stage_by_field": ["classify"], "stage_by_state": ["entities"]}.get(mode),
    )


def published(db: Any) -> list[str]:  # noqa: ANN401
    return [record.external_record_id for record in db.reindexed]


class TestReindex:
    @pytest.mark.parametrize("mode", MODES)
    async def test_a_record_the_folder_filter_leaves_out_is_removed_and_never_published(
        self, connector: SharePointConnector, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        await reindexed_world(connector, db)

        await run_reindex(connector, db, mode, ["k1", "x1"])

        assert "x1" not in stored(db)
        assert "x1" not in published(db)
        assert "k1" in stored(db)

    @pytest.mark.parametrize("mode", ["folder", "record_group", "status"])
    async def test_a_record_gone_moved_out_of_scope_or_filtered_out_at_the_source_is_removed_not_published(
        self, connector: SharePointConnector, api: Any, library: Library, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        library.items["n1"] = file("n1", "notes.txt", "k")
        library.serve("n1", read_of(library.items["n1"], "/Keep"))
        await reindexed_world(connector, db)
        set_filter(connector, EXCLUDED, file_extensions={"operator": "not_in", "type": "multiselect", "value": ["txt"]})
        library.serve("t1", graph_error(404, "itemNotFound"))
        library.serve("k1", read_of(file("k1", "keep.pdf", "x"), "/Excluded"))

        await run_reindex(connector, db, mode, ["t1", "k1", "n1", "k"])

        assert not {"t1", "k1", "n1"} & stored(db), "gone, moved into the excluded folder, and an excluded type"
        assert not {"t1", "k1", "n1"} & set(published(db))
        assert "k" in stored(db)

    @pytest.mark.parametrize("mode", MODES)
    async def test_a_file_moved_into_the_excluded_folder_since_the_sync_is_removed_in_every_mode(
        self, connector: SharePointConnector, library: Library, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        """Stored under Keep, at the source under Excluded now: the stage re-runs and the re-queue read it too."""
        await reindexed_world(connector, db)
        library.serve("k1", read_of(file("k1", "keep.pdf", "x"), "/Excluded"))

        await run_reindex(connector, db, mode, ["k1", "t1"])

        assert "k1" not in stored(db) and "k1" not in published(db)
        assert "t1" in published(db)

    @pytest.mark.parametrize("mode", MODES)
    async def test_a_file_that_cannot_be_read_is_neither_removed_nor_published_by_where_it_was_stored(
        self, connector: SharePointConnector, library: Library, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        """x1 is stored under Excluded and k1 under Keep; each may have moved since, and Graph answers 503 for both.
        Where the store has them decides neither: x1 is not trashed, k1 is not sent."""
        await reindexed_world(connector, db)
        library.serve("x1", graph_error(503, "serviceNotAvailable"))
        library.serve("k1", graph_error(503, "serviceNotAvailable"))

        await run_reindex(connector, db, mode, ["x1", "k1", "t1"])

        assert {"x1", "k1"} <= stored(db)
        assert not {"x1", "k1"} & set(published(db))
        assert "t1" in published(db)

    @pytest.mark.parametrize("mode", MODES)
    async def test_a_file_under_a_folder_moved_into_the_excluded_folder_since_the_sync_is_out_in_every_mode(
        self, connector: SharePointConnector, library: Library, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        """The file did not move; its folder did. Its folders are read afresh, not trusted as stored."""
        await reindexed_world(connector, db)
        library.serve("k", read_of(folder("k", "Keep", "x"), "/Excluded"))

        await run_reindex(connector, db, mode, ["k1"])

        assert "k1" not in stored(db) and "k1" not in published(db)

    @pytest.mark.parametrize("mode", MODES)
    async def test_a_file_deleted_at_the_source(
        self, connector: SharePointConnector, library: Library, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        """Pins declared limit 7: the stage re-runs and the re-queue still send a file Graph says is gone."""
        await reindexed_world(connector, db)
        library.serve("t1", graph_error(404, "itemNotFound"))

        await run_reindex(connector, db, mode, ["t1"])

        if mode in ("folder", "record_group", "status"):
            assert "t1" not in published(db) and "t1" not in stored(db)
        else:
            assert "t1" in published(db) and "t1" in stored(db)

    @pytest.mark.parametrize("mode", ["folder", "status"])
    async def test_a_reindex_reads_each_file_once(
        self, connector: SharePointConnector, library: Library, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        """The filter check's read of a file is the one the reindex uses; each folder above it is read once."""
        await reindexed_world(connector, db)
        library.api.requests.clear()

        await run_reindex(connector, db, mode, ["k1", "t1"])

        assert sorted(published(db)) == ["k1", "t1"]
        assert (library.reads("k1"), library.reads("t1"), library.reads("k")) == (1, 1, 1)

    async def test_with_no_folder_filter_a_stage_re_run_reads_nothing_at_the_source(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        await reindexed_world(connector, db)
        set_filter(connector)
        library.api.requests.clear()

        await run_reindex(connector, db, "stage_by_field", ["k1", "t1"])

        assert sorted(published(db)) == ["k1", "t1"]
        assert library.api.graph_calls() == []

    async def test_an_unchanged_record_in_scope_is_published(self, connector: SharePointConnector, db: Any) -> None:  # noqa: ANN401
        await reindexed_world(connector, db)

        await connector.reindex_records([db.records["k1"]])

        assert published(db) == ["k1"]

    async def test_a_file_at_the_top_of_its_library_is_placed_without_reading_the_root(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        await reindexed_world(connector, db)

        await connector.reindex_records([db.records["t1"]])

        assert published(db) == ["t1"]
        assert library.reads(ROOT) == 0, "the read of the file says its parent is the root"

    async def test_the_library_root_is_read_by_its_own_id_and_kept(self, connector: SharePointConnector, db: Any) -> None:  # noqa: ANN401
        await reindexed_world(connector, db)

        await connector.reindex_records([db.records[ROOT_RECORD]])

        assert ROOT_RECORD in stored(db)
        assert published(db) == [ROOT_RECORD]

    async def test_a_record_whose_folders_cannot_be_read_is_neither_published_nor_removed(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        await reindexed_world(connector, db)
        library.serve("k1", read_of(file("k1", "keep.pdf", "z"), "/Elsewhere"))
        library.serve("z", graph_error(403, "accessDenied"))

        writes = len(db.record_batches)

        await connector.reindex_records([db.records["k1"]])

        assert "k1" in stored(db) and published(db) == []
        assert len(db.record_batches) == writes, "not written again either"
        assert db.records["k1"].parent_external_record_id == "k"

    async def test_nothing_the_folder_filter_leaves_out_is_removed_until_a_sync_applied_it(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        await reindexed_world(connector, db, applied=False)
        library.serve("k1", read_of(file("k1", "keep.pdf", "x"), "/Excluded"))

        await run_reindex(connector, db, "status", ["x1", "k1"])

        assert {"x1", "k1"} <= stored(db), "a mistyped entry must not decide what a reindex deletes"
        assert published(db) == []

    async def test_the_reindex_itself_removes_nothing_until_a_sync_applied_the_filter(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """Its own read of the file decides too, as when the check before it could not read the file."""
        await reindexed_world(connector, db, applied=False)
        library.serve("k1", read_of(file("k1", "keep.pdf", "x"), "/Excluded"))

        await connector.reindex_records([db.records["k1"]])

        assert "k1" in stored(db), "a mistyped entry must not decide what a reindex deletes"
        assert published(db) == []

    async def test_saved_filters_that_cannot_be_read_stop_the_reindex(self, connector: SharePointConnector, db: Any) -> None:  # noqa: ANN401
        await reindexed_world(connector, db)
        connector.config_service.config = None

        with pytest.raises(FilterSettingsUnavailableError):
            await connector.reindex_records([db.records["k1"]])
        assert published(db) == []


# ---- Include --------------------------------------------------------------------------------------------------------


SUB = f"{DRIVE_ID}:y"
INNER = f"{DRIVE_ID}:n"
UNDER_SUB = {"y", "y1"}


def with_inner(library: Library) -> None:
    """Sub also holds y2.pdf and Inner/ (n) with n1.pdf."""
    add_item(library, file("y2", "y2.pdf", "y"), "/Excluded/Sub")
    add_item(library, folder("n", "Inner", "y"), "/Excluded/Sub")
    add_item(library, file("n1", "n1.pdf", "n"), "/Excluded/Sub/Inner")


async def included(connector: SharePointConnector, *values: str) -> None:
    """Everything synced with no filter, then In on ``values`` applied by a full sync."""
    await sync(connector)
    set_filter(connector, *values, operator="in")
    await sync(connector, full=True)


class TestInclude:
    def test_include_is_offered(self) -> None:
        fields = SharePointConnector._connector_metadata["config"]["filters"]["sync"]["schema"]["fields"]
        field = next(f for f in fields if f["name"] == "folder_ids")

        assert sorted(field["operators"]) == ["in", "not_in"]
        assert "not available" not in field["description"]
        assert issubclass(SharePointConnector, FolderIdScoped)

    async def test_a_first_sync_under_include_writes_the_chosen_folder_and_the_folders_above_it(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, SUB, operator="in")

        await sync(connector)

        # The library's root and Excluded are kept for their access; Excluded's own file and the rest are not.
        assert stored(db) == {ROOT_RECORD, "x", "y", "y1"}
        assert connector.config_service.values[MARK]["applied"] == connector.folder_scope(connector.sync_filters).key()
        assert token(checkpoints) == "d1"
        assert sent(connector, "were not found") == []

    async def test_include_set_after_a_sync_removes_the_rest(
        self, connector: SharePointConnector, db: Any,  # noqa: ANN401
    ) -> None:
        await included(connector, SUB)

        assert stored(db) == {ROOT_RECORD, "x", "y", "y1"}
        assert sent(connector, "was removed")

    async def test_a_page_is_never_left_out(self, connector: SharePointConnector, api: Any, db: Any) -> None:  # noqa: ANN401
        """Pages are in no folder: In names none that holds them, so they stay, as under Not in."""
        api.on("GET", PAGES, page([{"id": "pg1", "name": "home.aspx", "title": "Home", "eTag": "pe1",
                                    "webUrl": f"{SITE_URL}/SitePages/home.aspx", "createdDateTime": CREATED,
                                    "lastModifiedDateTime": MODIFIED, "createdBy": {"user": {"displayName": "Ana"}}}]))

        await included(connector, SUB)

        assert stored(db) == {ROOT_RECORD, "x", "y", "y1", "pg1"}
        assert isinstance(db.records["pg1"], SharePointPageRecord)

    async def test_a_file_moved_into_the_chosen_folder_is_written_and_one_moved_out_is_removed(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, SUB, operator="in")
        await sync(connector)
        moved_in, moved_out = file("t1", "top.pdf", "y"), file("y1", "y1.pdf", "k")
        add_item(library, moved_in, "/Excluded/Sub")
        add_item(library, moved_out, "/Keep")
        library.changes["d1"] = ([moved_in, moved_out], "d2")

        await sync(connector)

        assert stored(db) == {ROOT_RECORD, "x", "y", "t1"}
        assert token(checkpoints) == "d2"

    async def test_a_renamed_chosen_folder_stays_chosen(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, SUB, operator="in")
        await sync(connector)
        renamed = {**folder("y", "Specs", "x"), "eTag": "e-y2"}
        add_item(library, renamed, "/Excluded")
        library.changes["d1"] = ([renamed], "d2")

        await sync(connector)

        assert stored(db) == {ROOT_RECORD, "x", "y", "y1"} and db.records["y"].record_name == "Specs"
        assert token(checkpoints) == "d2"

    async def test_the_chosen_folder_moved_elsewhere_keeps_its_content(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Sub moves under Keep: Keep is above it now. It is in delta's changes only if it changed, so a full sync
        writes it; the run of the move keeps Sub and what is in it."""
        set_filter(connector, SUB, operator="in")
        await sync(connector)
        moved = folder("y", "Sub", "k")
        add_item(library, moved, "/Keep")
        library.changes["d1"] = ([moved], "d2")

        await sync(connector)
        assert UNDER_SUB <= stored(db) and "k1" not in stored(db)

        await sync(connector, full=True)
        assert stored(db) == {ROOT_RECORD, "k", "y", "y1"}

    async def test_a_chosen_folder_deleted_holds_the_filter_and_tells_the_admin_once(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, SUB, operator="in")
        await sync(connector)
        library.serve("y", graph_error(404, "itemNotFound"))
        library.items.pop("y")
        library.items.pop("y1")
        library.changes["d1"] = ([{**folder("y", "Sub", "x"), "deleted": {"state": "deleted"}},
                                  {**file("y1", "y1.pdf", "y"), "deleted": {"state": "deleted"}}], "d2")

        await sync(connector)
        await sync(connector)

        assert not UNDER_SUB & stored(db) and "x" in stored(db)
        told = sent(connector, "were not found")
        assert len(told) == 1 and "entry 1" in told[0]["message"]
        assert connector.config_service.values[MARK] == {"applied": None}

    async def test_nested_chosen_folders_keep_both(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        with_inner(library)

        await included(connector, EXCLUDED, INNER)

        assert stored(db) == {ROOT_RECORD, "x", "x1", "y", "y1", "y2", "n", "n1"}

    async def test_a_folder_above_the_chosen_one_that_delta_reports_new_is_listed(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Not in Excluded, then In Sub, met by a run that reads only delta's changes. Excluded is reported (renamed)
        and is new to the store: it is above Sub, so it is written, and listed, as delta does not report what is in
        it. Sub and y1 were never synced and are written; x1 is not."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        assert not UNDER_EXCLUDED & stored(db)
        set_filter(connector, SUB, operator="in")
        renamed = {**folder("x", "Excluded 2", children=2), "eTag": "e-x2"}
        library.items["x"] = renamed
        library.serve("x", read_of(renamed))
        library.changes["d1"] = ([renamed], "d2")

        await sync(connector)

        assert {"x", "y", "y1"} <= stored(db) and "x1" not in stored(db)
        assert token(checkpoints) == "d2"

    async def test_a_folder_moved_out_of_a_chosen_one_keeps_only_the_path_to_the_chosen_folder_in_it(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """A folder kept only for a chosen folder in it, moved out of a chosen one. In [Excluded, Inner], Inner inside Sub inside Excluded. Sub moves to the
        root: delta reports Sub alone. Sub stays, as it holds Inner; y1 and y2 were in scope only through Excluded
        and go in the same run, contents first."""
        with_inner(library)
        await included(connector, EXCLUDED, INNER)
        moved = folder("y", "Sub")
        add_item(library, moved, "")
        library.changes["d1"] = ([moved], "d2")

        await sync(connector)

        assert stored(db) == {ROOT_RECORD, "x", "x1", "y", "n", "n1"}
        assert db.records["y"].parent_external_record_id == ROOT_RECORD
        assert token(checkpoints) == "d2"


    async def test_a_folder_kept_only_for_a_chosen_one_moved_into_another_chosen_one_is_listed(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """In [Sub, Keep]: Excluded is stored only as the folder above Sub, x1 is not. Excluded moves under Keep, and
        delta reports Excluded alone: all in it is in scope now, so it is listed and x1 is written."""
        set_filter(connector, SUB, f"{DRIVE_ID}:k", operator="in")
        await sync(connector)
        assert "x" in stored(db) and "x1" not in stored(db)
        moved = folder("x", "Excluded", "k", children=2)
        add_item(library, moved, "/Keep")
        library.changes["d1"] = ([moved], "d2")

        await sync(connector)

        assert {"x", "x1", "y", "y1", "k", "k1"} <= stored(db)
        assert token(checkpoints) == "d2"

    async def test_a_folder_above_a_chosen_one_moved_since_the_last_sync_brings_its_new_parent(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """In [Sub]: Excluded, above Sub, moves under a new folder Q. The path to Sub is located at the source, not
        where the store still has Excluded, so Q is kept for its access although delta reports it before Excluded."""
        set_filter(connector, SUB, operator="in")
        await sync(connector)
        add_item(library, folder("q", "Q"), "")
        moved = folder("x", "Excluded", "q", children=2)
        add_item(library, moved, "/Q")
        library.changes["d1"] = ([library.items["q"], moved], "d2")

        await sync(connector)

        assert {"q", "x", "y", "y1"} <= stored(db)
        assert not db.records["q"].is_placeholder
        assert db.records["x"].parent_external_record_id == "q"
        assert token(checkpoints) == "d2"

    async def test_a_folder_above_a_chosen_one_moved_after_the_run_located_it_is_written_by_a_full_listing_next(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """In [Sub]: the run locates Sub under Excluded at the root; before it reads the changes, Excluded moves under
        a new folder Q. Q is not on the located path, so the run does not write Excluded and drops the library's token;
        the next run locates the path again, lists the library in full and writes both."""
        set_filter(connector, SUB, operator="in")
        await sync(connector)
        locate = connector._folder_filter_held

        async def then_moved(scope: FolderIdScope) -> bool:
            held = await locate(scope)
            if "q" not in library.items:
                add_item(library, folder("q", "Q"), "")
                moved = folder("x", "Excluded", "q", children=2)
                add_item(library, moved, "/Q")
                library.changes["d1"] = ([library.items["q"], moved], "d2")
            return held

        monkeypatch.setattr(connector, "_folder_filter_held", then_moved)

        with pytest.raises(SharePointSyncIncomplete):
            await sync(connector)
        assert checkpoints.values_for(f"{SITE_ID}/{DRIVE_ID}") is None, "the library is listed in full next"
        assert db.records["x"].parent_external_record_id != "q"

        await sync(connector)

        assert {"q", "x", "y", "y1"} <= stored(db)
        assert not db.records["q"].is_placeholder
        assert db.records["x"].parent_external_record_id == "q"


class TestKeptPathMovedAcrossPages:
    async def test_a_new_folder_above_a_chosen_one_on_an_earlier_page_is_written_by_the_next_run(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """In [Sub]: after the run located Sub, Excluded moves under a new folder Q. Delta reports Q on page 1, whose
        token is saved, and Excluded on page 2. The library is listed in full by the next run, which writes Q."""
        set_filter(connector, SUB, operator="in")
        await sync(connector)
        locate = connector._folder_filter_held

        async def then_moved(scope: FolderIdScope) -> bool:
            held = await locate(scope)
            if "q" not in library.items:
                add_item(library, folder("q", "Q"), "")
                moved = folder("x", "Excluded", "q", children=2)
                add_item(library, moved, "/Q")
                library.changes["d1"] = ([library.items["q"]], "next-2")
                library.changes["next-2"] = ([moved], "d2")
            return held

        monkeypatch.setattr(connector, "_folder_filter_held", then_moved)
        with pytest.raises(SharePointSyncIncomplete):
            await sync(connector)

        await sync(connector)

        assert {"q", "x", "y", "y1"} <= stored(db)
        assert not db.records["q"].is_placeholder
        assert db.records["x"].parent_external_record_id == "q"


class TestIncludeHeld:
    async def test_an_entry_not_found_removes_nothing_writes_nothing_new_outside_and_keeps_what_is_stored(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        library.serve("missing", graph_error(404, "itemNotFound"))
        await sync(connector)
        everything = stored(db)
        set_filter(connector, SUB, f"{DRIVE_ID}:missing", operator="in")
        await sync(connector, full=True)
        assert stored(db) == everything and db.deleted == []
        new_outside, new_inside = file("k2", "k2.pdf", "k"), file("y3", "y3.pdf", "y")
        edited = file("k1", "keep-v2.pdf", "k", etag="e2")
        add_item(library, new_outside, "/Keep")
        add_item(library, new_inside, "/Excluded/Sub")
        library.items["k1"] = edited
        library.changes["d1"] = ([new_outside, new_inside, edited], "d2")

        await sync(connector)

        assert stored(db) == everything | {"y3"} and db.deleted == []
        assert db.records["k1"].record_name == "keep-v2.pdf"
        assert token(checkpoints) == "d2"
        told = sent(connector, "were not found")
        assert len(told) == 1 and "entry 2" in told[0]["message"]
        assert MARK not in connector.config_service.values or connector.config_service.values[MARK] == {"applied": None}

        set_filter(connector, SUB, operator="in")
        await sync(connector, full=True)
        assert stored(db) == {ROOT_RECORD, "x", "y", "y1", "y3"}


class TestIncludeReindex:
    @pytest.mark.parametrize("mode", MODES)
    async def test_a_record_include_leaves_out_is_never_published(
        self, connector: SharePointConnector, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        await sync(connector)
        for record in db.records.values():
            record.org_id, record.indexing_status = db.org_id, ProgressStatus.QUEUED.value
        set_filter(connector, SUB, operator="in")
        connector.config_service.values[MARK] = {"applied": connector.folder_scope(connector.sync_filters).key()}
        connector.sync_filters = FilterCollection()

        await run_reindex(connector, db, mode, ["k1", "t1", "y1"])

        assert not {"k1", "t1"} & set(published(db))
        assert "y1" in published(db) or mode == "folder"


def _a_file_record() -> Any:  # noqa: ANN401
    from app.models.entities import FileRecord

    return FileRecord(
        id="rec-k1", record_name="keep.pdf", record_type="FILE", record_group_type=RecordGroupType.DRIVE,
        external_record_id="k1", external_record_group_id=DRIVE_ID, version=0, origin="CONNECTOR",
        connector_name="SHAREPOINT ONLINE", connector_id=CONNECTOR_ID, is_file=True, extension="pdf",
    )


# ---- the picker ------------------------------------------------------------------------------------------------------


def search_hit(resource: dict[str, Any]) -> dict[str, Any]:
    return {"hitId": resource.get("id", "h"), "rank": 1, "summary": "", "resource": resource}


def serve_search(api: Any, *resources: dict[str, Any]) -> list[dict[str, Any]]:  # noqa: ANN401
    asked: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        import json

        asked.append(json.loads(request.content)["requests"][0])
        return json_response({"value": [{"searchTerms": ["x"], "hitsContainers": [
            {"hits": [search_hit(r) for r in resources], "total": len(resources), "moreResultsAvailable": False}]}]})

    api.on("POST", "/v1.0/search/query", answer)
    return asked


def drive_item_hit(item_id: str | None, name: str, *, drive_id: str = DRIVE_ID, web_url: str | None = None,
                   **facets: dict) -> dict[str, Any]:
    """A driveItem hit as the search documentation shows one: no facet says what it is."""
    resource: dict[str, Any] = {
        "@odata.type": "#microsoft.graph.driveItem", "name": name,
        "webUrl": web_url or f"{SITE_URL}/Documents/{name}", "parentReference": {"siteId": SITE_ID, "driveId": drive_id,
                                                                                    "sharepointIds": {"listId": "l1"}},
        **facets,
    }
    if item_id:
        resource["id"] = item_id
    return resource


class TestPicker:
    async def test_folders_are_found_by_name_and_labelled_with_their_path_in_the_library(
        self, connector: SharePointConnector, api: Any, library: Library,  # noqa: ANN401
    ) -> None:
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}", {"id": DRIVE_ID, "name": "Documents"})
        asked = serve_search(
            api,
            drive_item_hit("y", "Sub"),
            drive_item_hit("x1", "x1.pdf"),
            drive_item_hit("t1", "top.pdf", file={"mimeType": "application/pdf"}),
            drive_item_hit(None, "Specs"),
            drive_item_hit("od", "Private", web_url="https://contoso-my.sharepoint.com/personal/ana/Documents/Private"),
            drive_item_hit("sp", "Archive", web_url=f"{SITE_URL}/SitePages/Archive"),
        )

        response = await connector.get_filter_options("folder_ids", search="su")

        assert [(o.id, o.label) for o in response.options] == [(f"{DRIVE_ID}:y", "Excluded/Sub (Documents)")]
        assert asked[0]["entityTypes"] == ["driveItem"]
        assert asked[0]["query"]["queryString"] == "su* AND isDocument=false"
        assert library.reads("x1") == 1, "a hit is read to tell a folder from a file"
        assert library.reads("t1") == 0, "a hit that says it is a file is not read"

    async def test_a_folder_search_returns_with_an_unknown_file_type_is_found(
        self, connector: SharePointConnector, api: Any, library: Library,  # noqa: ANN401
    ) -> None:
        """As a live tenant answers: Microsoft Search gives a folder a file facet of application/octet-stream and no
        folder facet. The read tells it is a folder."""
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}", {"id": DRIVE_ID, "name": "Documents"})
        serve_search(api, drive_item_hit("y", "Sub", file={"mimeType": "application/octet-stream"}))

        response = await connector.get_filter_options("folder_ids", search="su")

        assert [(o.id, o.label) for o in response.options] == [(f"{DRIVE_ID}:y", "Excluded/Sub (Documents)")]
        assert library.reads("y") == 1

    async def test_a_hit_the_app_may_not_read_is_left_out_not_a_failure(
        self, connector: SharePointConnector, api: Any, library: Library,  # noqa: ANN401
    ) -> None:
        """A search can return items the app's permissions do not reach: reading one is refused (403). The picker
        leaves it out and still offers the folders it can read."""
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}", {"id": DRIVE_ID, "name": "Documents"})
        library.serve("x1", graph_error(403, "accessDenied"))
        serve_search(api, drive_item_hit("x1", "Locked", file={"mimeType": "application/octet-stream"}),
                     drive_item_hit("y", "Sub", file={"mimeType": "application/octet-stream"}))

        response = await connector.get_filter_options("folder_ids", search="su")

        assert [(o.id, o.label) for o in response.options] == [(f"{DRIVE_ID}:y", "Excluded/Sub (Documents)")]

    @pytest.mark.parametrize(("typed", "expected"), [
        (f"{DRIVE_ID}:x", [(f"{DRIVE_ID}:x", "Excluded (Documents)")]),
        (f"{DRIVE_ID}:t1", []),
        (f"{DRIVE_ID}:gone", []),
        (f"{DRIVE_ID}:{ROOT}", []),
    ])
    async def test_a_typed_folder_id_is_read_directly(
        self, connector: SharePointConnector, api: Any, library: Library, typed: str, expected: list,  # noqa: ANN401
    ) -> None:
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}", {"id": DRIVE_ID, "name": "Documents"})
        library.serve("gone", graph_error(404, "itemNotFound"))
        asked = serve_search(api)

        response = await connector.get_filter_options("folder_ids", search=f"  {typed} ")

        assert [(o.id, o.label) for o in response.options] == expected
        assert asked == [] and response.has_more is False

    async def test_search_text_graph_refuses_as_an_id_gives_no_option(
        self, connector: SharePointConnector, api: Any, library: Library,  # noqa: ANN401
    ) -> None:
        """'Q1:2026' is shaped like {drive}:{item}; Graph answers 400 for it. No option, not an error."""
        api.on("GET", "/v1.0/drives/Q1/items/2026", graph_error(400, "invalidRequest"))

        response = await connector.get_filter_options("folder_ids", search="Q1:2026")

        assert response.options == []

    async def test_a_link_to_a_library_that_is_not_synced_gives_no_option(
        self, connector: SharePointConnector, api: Any, db: Any,  # noqa: ANN401
    ) -> None:
        response = await connector.get_filter_options(
            "folder_ids", search="https://contoso.sharepoint.com/sites/other/Shared%20Documents/Specs")

        assert response.options == []

    @pytest.mark.parametrize("link", ["https://[", "https://contoso.sharepoint.com:port/sites/eng/Shared%20Documents"])
    async def test_a_malformed_link_gives_no_option(
        self, connector: SharePointConnector, api: Any, link: str,  # noqa: ANN401
    ) -> None:
        api.requests.clear()

        response = await connector.get_filter_options("folder_ids", search=link)

        assert response.success and response.options == []
        assert api.graph_calls() == []

    async def test_a_typed_id_is_offered_as_graph_names_the_folder(
        self, connector: SharePointConnector, api: Any, library: Library,  # noqa: ANN401
    ) -> None:
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}", {"id": DRIVE_ID, "name": "Documents"})
        api.on("GET", f"/v1.0/drives/{DRIVE_ID.upper()}/items/X", read_of(*TREE["x"]))

        response = await connector.get_filter_options("folder_ids", search=f"{DRIVE_ID.upper()}:X")

        assert [o.id for o in response.options] == [f"{DRIVE_ID}:x"]

    async def test_a_folder_of_site_pages_is_never_offered(
        self, connector: SharePointConnector, api: Any, library: Library,  # noqa: ANN401
    ) -> None:
        """The hit reads as a folder, but its address is in Site Pages."""
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}", {"id": DRIVE_ID, "name": "Site Pages"})
        library.serve("sp", read_of(folder("sp", "Archive")))
        serve_search(api, drive_item_hit("sp", "Archive", web_url=f"{SITE_URL}/SitePages/Archive"))

        response = await connector.get_filter_options("folder_ids", search="arch")

        assert response.options == []

    @pytest.mark.parametrize(("link", "expected"), [
        (f"{SITE_URL}/Documents/Forms/AllItems.aspx?id=%2Fsites%2Feng%2FDocuments%2FExcluded%2FSub&viewid=v1",
         [(f"{DRIVE_ID}:y", "Excluded/Sub (Documents)")]),
        (f"{SITE_URL}/Documents/Excluded/Sub", [(f"{DRIVE_ID}:y", "Excluded/Sub (Documents)")]),
        (f"{SITE_URL}/Other/Excluded", []),
        ("https://contoso.sharepoint.com/:f:/s/eng/EabcDEF", []),
    ])
    async def test_a_typed_folder_link_is_read_through_its_stored_library(
        self, connector: SharePointConnector, api: Any, db: Any, link: str, expected: list,  # noqa: ANN401
    ) -> None:
        db.record_groups[DRIVE_ID] = RecordGroup(
            id="rg-docs", external_group_id=DRIVE_ID, name="Documents", group_type=RecordGroupType.DRIVE,
            connector_name="SHAREPOINT ONLINE", connector_id=CONNECTOR_ID, web_url=f"{SITE_URL}/Documents",
        )
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}", {"id": DRIVE_ID, "name": "Documents"})
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/root:/Excluded/Sub", read_of(folder("y", "Sub", "x"), "/Excluded"))
        asked = serve_search(api)

        response = await connector.get_filter_options("folder_ids", search=link)

        assert [(o.id, o.label) for o in response.options] == expected
        assert asked == [], "a link is read, never searched for"


# ---- a folder back in scope that a held run wrote under an excluded folder ----------------------------------------


def add_item(library: Library, item: dict[str, Any], path: str) -> None:
    """Put an item in the library as it is now, and serve a read of it."""
    library.items[item["id"]] = item
    library.serve(item["id"], read_of(item, path))


async def held_sync(connector: SharePointConnector) -> None:
    with pytest.raises(SharePointSyncIncomplete):
        await sync(connector)


async def keep_written_under_excluded_while_held(
    connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
) -> None:
    """The filter applied; then x answers 503 and delta reports Keep moved into it, so a held run writes Keep there;
    then a held run sees kn.pdf added in Keep, which is new and under an excluded folder, so it is not written."""
    set_filter(connector, EXCLUDED)
    await sync(connector)
    assert connector.config_service.values[MARK]["applied"] is not None
    library.serve("x", graph_error(503, "serviceNotAvailable"))
    moved_in = folder("k", "Keep", "x")
    add_item(library, moved_in, "/Excluded")
    library.changes["d1"] = ([moved_in], "d2")
    await held_sync(connector)
    assert db.records["k"].parent_external_record_id == "x"
    new_file = file("kn", "kn.pdf", "k")
    add_item(library, new_file, "/Excluded/Keep")
    library.changes["d2"] = ([new_file], "d3")
    await held_sync(connector)
    assert "kn" not in stored(db)


def heal(library: Library) -> None:
    library.serve("x", read_of(*TREE["x"]))


async def inner_and_held_files(connector: SharePointConnector, library: Library, db: Any) -> None:  # noqa: ANN401
    """Keep/Inner (i: i1) synced; a held run writes Keep under x; kn (in Keep) and i2 (in Inner) are added while
    held and not written. The held runs end at d4."""
    add_item(library, folder("i", "Inner", "k"), "/Keep")
    add_item(library, file("i1", "i1.pdf", "i"), "/Keep/Inner")
    await keep_written_under_excluded_while_held(connector, library, db)
    add_item(library, file("i2", "i2.pdf", "i"), "/Excluded/Keep/Inner")
    library.changes["d3"] = ([file("i2", "i2.pdf", "i")], "d4")
    await held_sync(connector)
    assert not {"kn", "i2"} & stored(db)


DEPTH = 9


def deep_folders(library: Library) -> list[str]:
    """Keep/L1/.../L9, a file in each."""
    ids, parent, path = [], "k", "/Keep"
    for n in range(1, DEPTH + 1):
        fid = f"l{n}"
        add_item(library, folder(fid, f"L{n}", parent, children=2), path)
        path = f"{path}/L{n}"
        add_item(library, file(f"{fid}f", f"{fid}.pdf", fid), path)
        ids.append(fid)
        parent = fid
    return ids


class TestHeldThenMovedOut:
    @pytest.mark.parametrize("moved_out_while_held", [False, True], ids=["in-a-healthy-run", "in-a-held-run"])
    async def test_a_file_added_while_held_under_an_excluded_folder_is_synced_once_its_folder_is_back(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
        moved_out_while_held: bool,
    ) -> None:
        await keep_written_under_excluded_while_held(connector, library, db)
        back = folder("k", "Keep", children=2)
        add_item(library, back, "")
        library.changes["d3"] = ([back], "d4")
        if moved_out_while_held:
            await held_sync(connector)
        library.serve("x", read_of(*TREE["x"]))

        await sync(connector)

        assert {"k", "k1", "kn"} <= stored(db), "kn.pdf is in scope at the source"
        assert db.records["kn"].parent_external_record_id == "k"
        assert not UNDER_EXCLUDED & stored(db)
        assert library.listings("k") == 1
        assert token(checkpoints) == "d4"

    async def test_without_the_hold_the_file_comes_back_with_its_folder(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        moved_in = folder("k", "Keep", "x")
        add_item(library, moved_in, "/Excluded")
        library.changes["d1"] = ([moved_in], "d2")
        await sync(connector)
        assert "k" not in stored(db)
        new_file = file("kn", "kn.pdf", "k")
        add_item(library, new_file, "/Excluded/Keep")
        library.changes["d2"] = ([new_file], "d3")
        await sync(connector)
        back = folder("k", "Keep", children=2)
        add_item(library, back, "")
        library.changes["d3"] = ([back], "d4")

        await sync(connector)

        assert {"k", "k1", "kn"} <= stored(db)

    async def test_a_folder_under_one_a_held_run_wrote_there_is_listed_when_it_alone_moves_out(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Keep/Inner is stored under Keep, which a held run wrote under x. Inner alone moves to the root: its stored
        folders place it under x, so what was added in it while held is listed."""
        inner = folder("i", "Inner", "k")
        add_item(library, inner, "/Keep")
        add_item(library, file("i1", "i1.pdf", "i"), "/Keep/Inner")
        await keep_written_under_excluded_while_held(connector, library, db)
        assert {"i", "i1"} <= stored(db)
        add_item(library, file("i2", "i2.pdf", "i"), "/Excluded/Keep/Inner")
        library.changes["d3"] = ([file("i2", "i2.pdf", "i")], "d4")
        await held_sync(connector)
        assert "i2" not in stored(db)
        library.serve("x", read_of(*TREE["x"]))
        out = folder("i", "Inner", children=2)
        add_item(library, out, "")
        library.changes["d4"] = ([out], "d5")

        await sync(connector)

        assert {"i", "i1", "i2"} <= stored(db)
        assert library.listings("i") == 1
        assert token(checkpoints) == "d5"

    async def test_a_folder_listed_by_delta_before_its_parent_came_back_is_placed_by_the_store(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Keep and Keep/Inner come back in one delta page, Inner first. Where this run's walk puts Keep would place
        Inner in scope, and Keep's listing skips what delta already listed; the store still has Inner under x."""
        inner = folder("i", "Inner", "k")
        add_item(library, inner, "/Keep")
        add_item(library, file("i1", "i1.pdf", "i"), "/Keep/Inner")
        await keep_written_under_excluded_while_held(connector, library, db)
        add_item(library, file("i2", "i2.pdf", "i"), "/Excluded/Keep/Inner")
        library.changes["d3"] = ([file("i2", "i2.pdf", "i")], "d4")
        await held_sync(connector)
        assert "i2" not in stored(db)
        library.serve("x", read_of(*TREE["x"]))
        back = folder("k", "Keep", children=3)
        add_item(library, back, "")
        library.changes["d4"] = ([folder("i", "Inner", "k", children=2), back], "d5")

        await sync(connector)

        assert {"i", "i1", "i2", "k", "kn"} <= stored(db)
        assert library.listings("i") == 1
        assert token(checkpoints) == "d5"

    async def test_a_folder_under_a_stand_in_is_listed_even_where_the_source_has_it_in_scope(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Keep is stored only as a stand-in, so the store cannot say where Inner was. The source would place it in
        scope, but that says where it is now, not what was synced: it is listed."""
        inner = folder("i", "Inner", "k")
        add_item(library, inner, "/Keep")
        add_item(library, file("i1", "i1.pdf", "i"), "/Keep/Inner")
        set_filter(connector, EXCLUDED)
        await sync(connector)
        db.records["k"].is_placeholder = True
        library.changes["d1"] = ([folder("i", "Inner", "k")], "d2")

        await sync(connector)

        assert library.listings("i") == 1
        assert {"i", "i1"} <= stored(db)
        assert token(checkpoints) == "d2"

    async def test_while_held_a_folder_still_under_the_excluded_folder_is_not_listed(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Delta reports Keep again while it is under x and the filter holds: it is written where it is, and nothing
        under an excluded folder is listed."""
        await keep_written_under_excluded_while_held(connector, library, db)
        library.changes["d3"] = ([folder("k", "Keep", "x", children=2)], "d4")

        await held_sync(connector)

        assert library.listings("k") == 0
        assert "kn" not in stored(db)

    async def test_a_stored_folder_in_scope_that_delta_reports_is_not_listed(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """The usual case: a folder in scope changed (a file in it did). It is stored where it is, so it costs no
        listing."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        add_item(library, file("k2", "k2.pdf", "k"), "/Keep")
        library.changes["d1"] = ([folder("k", "Keep", children=2), file("k2", "k2.pdf", "k")], "d2")

        await sync(connector)

        assert "k2" in stored(db)
        assert library.listings("k") == 0
        assert token(checkpoints) == "d2"

    async def test_a_folder_stored_under_the_bare_id_of_the_library_root_is_not_listed(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Older runs stored the root's children under its bare id. The store places them at the root all the same,
        so they cost no listing."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        db.records["k"].parent_external_record_id = ROOT
        library.changes["d1"] = ([folder("k", "Keep")], "d2")

        await sync(connector)

        assert library.listings("k") == 0
        assert token(checkpoints) == "d2"

    async def test_a_stored_folder_the_store_cannot_place_is_listed(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Keep's stored parent is a folder the store does not hold. Its place is then unknown from the store, and a
        doubt costs a listing, never content."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        db.records["k"].parent_external_record_id = "gone"
        library.changes["d1"] = ([folder("k", "Keep")], "d2")

        await sync(connector)

        assert library.listings("k") == 1
        assert {"k", "k1"} <= stored(db)
        assert token(checkpoints) == "d2"

    @pytest.mark.parametrize(
        "pages",
        [
            "keep-then-inner",       # one page, Keep first
            "inner-then-keep",       # one page, Inner first
            "inner|keep",            # two pages, Inner on the first
            "keep|inner",            # two pages, Keep on the first
            "keep|inner-stale",      # two pages; Inner's second report carries a new eTag
        ],
    )
    async def test_what_was_added_while_held_comes_back_in_any_order(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any, pages: str,  # noqa: ANN401
    ) -> None:
        await inner_and_held_files(connector, library, db)
        heal(library)
        back = folder("k", "Keep", children=3)
        add_item(library, back, "")
        inner = folder("i", "Inner", "k", children=2)
        if pages == "keep|inner-stale":
            inner = {**inner, "eTag": "e-i-2"}
        order = {"keep-then-inner": [[back, inner]], "inner-then-keep": [[inner, back]], "inner|keep": [[inner], [back]],
                 "keep|inner": [[back], [inner]], "keep|inner-stale": [[back], [inner]]}[pages]
        if len(order) == 1:
            library.changes["d4"] = (order[0], "d5")
        else:
            library.changes["d4"] = (order[0], "next-p2")
            library.changes["next-p2"] = (order[1], "d5")

        await sync(connector)

        assert {"k", "k1", "kn", "i", "i1", "i2"} <= stored(db)
        assert not UNDER_EXCLUDED & stored(db)
        assert library.listings("k") <= 1 and library.listings("i") <= 1
        assert token(checkpoints) == "d5"

    @pytest.mark.parametrize("first", ["inner-folder", "a-file-of-inner"])
    async def test_what_delta_left_out_on_an_earlier_page_than_its_folder_back_is_listed_with_that_folder(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any, first: str,  # noqa: ANN401
    ) -> None:
        """Page 1 reports Inner (or a changed file of it) while the store still has Keep under x, where a held run
        wrote it: the run places it under x, so its stored records go. Page 2 reports Keep back at the root, and
        Keep's listing places and writes what page 1 left out, and what is under it, in the same run."""
        await inner_and_held_files(connector, library, db)
        heal(library)
        back = folder("k", "Keep", children=3)
        add_item(library, back, "")
        if first == "inner-folder":
            reported = folder("i", "Inner", "k", children=2)
        else:
            reported = {**file("i1", "i1.pdf", "i"), "eTag": "e1-2"}
            add_item(library, reported, "/Keep/Inner")
        library.changes["d4"] = ([reported], "next-p2")
        library.changes["next-p2"] = ([back], "d5")

        await sync(connector)

        assert {"k", "k1", "kn", "i", "i1", "i2"} <= stored(db), "in scope at the source after one healthy run"
        assert not UNDER_EXCLUDED & stored(db)
        assert library.listings("k") == 1 and library.listings("i") == 1
        assert token(checkpoints) == "d5"

        await sync(connector)
        assert {"k", "k1", "kn", "i", "i1", "i2"} <= stored(db)

    async def test_a_file_delta_left_out_that_is_in_a_folder_listed_later_in_the_run_is_written(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Page 1 reports y1 under Sub, in x; it is then moved into Keep, which page 2 reports back at the root and a
        listing reads. y1 is written from that listing: delta does not report it again."""
        await keep_written_under_excluded_while_held(connector, library, db)
        heal(library)
        back = folder("k", "Keep", children=2)
        add_item(library, back, "")
        moved = file("y1", "y1.pdf", "k")
        add_item(library, {**moved, "eTag": "e-moved"}, "/Keep")
        library.changes["d3"] = ([{**file("y1", "y1.pdf", "y"), "eTag": "e-old"}], "next-p2")
        library.changes["next-p2"] = ([back], "d4")

        await sync(connector)

        assert {"k", "k1", "kn", "y1"} <= stored(db), "y1 is in Keep at the source now"
        assert not {"x", "x1", "y"} & stored(db)
        assert token(checkpoints) == "d4"

    async def test_inner_alone_reported_on_a_later_page_after_a_file_of_keep(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Keep stays under x; Inner alone moves out, reported after a file of Keep changed on page 1 (so the run's
        walk and the store-only walk both met Keep first)."""
        await inner_and_held_files(connector, library, db)
        heal(library)
        k1 = {**file("k1", "keep.pdf", "k"), "eTag": "e1-2"}
        add_item(library, k1, "/Excluded/Keep")
        out = folder("i", "Inner", children=2)
        add_item(library, out, "")
        library.changes["d4"] = ([k1], "next-p2")
        library.changes["next-p2"] = ([out], "d5")

        await sync(connector)

        assert {"i", "i1", "i2"} <= stored(db)
        assert not ({"k", "k1", "kn"} | UNDER_EXCLUDED) & stored(db)
        assert token(checkpoints) == "d5"

    async def test_out_then_back_in_then_a_new_file_then_out_after_the_hold(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        await keep_written_under_excluded_while_held(connector, library, db)
        add_item(library, folder("k", "Keep", children=2), "")
        library.changes["d3"] = ([folder("k", "Keep", children=2)], "d4")
        await held_sync(connector)  # out while held: listed, kn written
        assert "kn" in stored(db)
        add_item(library, folder("k", "Keep", "x", children=2), "/Excluded")
        library.changes["d4"] = ([folder("k", "Keep", "x", children=2)], "d5")
        await held_sync(connector)  # back in while held: written under x
        assert db.records["k"].parent_external_record_id == "x"
        add_item(library, file("kn2", "kn2.pdf", "k"), "/Excluded/Keep")
        library.changes["d5"] = ([file("kn2", "kn2.pdf", "k")], "d6")
        await held_sync(connector)
        assert "kn2" not in stored(db)
        heal(library)
        add_item(library, folder("k", "Keep", children=3), "")
        library.changes["d6"] = ([folder("k", "Keep", children=3)], "d7")

        await sync(connector)

        assert {"k", "k1", "kn", "kn2"} <= stored(db)
        assert not UNDER_EXCLUDED & stored(db)
        assert token(checkpoints) == "d7"

    async def test_reported_out_then_in_on_one_page_while_held_lists_nothing_excluded(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Graph lists Keep twice in one page: at the root, then under x (where it is). Nothing new under it may be
        written; after the hold ends, the first healthy run removes Keep and what is under it."""
        await keep_written_under_excluded_while_held(connector, library, db)
        library.changes["d3"] = ([folder("k", "Keep", children=2), folder("k", "Keep", "x", children=2)], "d4")
        await held_sync(connector)
        assert "kn" not in stored(db), "kn is under x at the source"
        heal(library)
        await sync(connector)
        assert not ({"k", "k1", "kn"} | UNDER_EXCLUDED) & stored(db)

    async def test_listed_on_page_one_back_under_x_on_page_two_is_gone_by_the_end_of_the_run(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        await keep_written_under_excluded_while_held(connector, library, db)
        heal(library)
        library.changes["d3"] = ([folder("k", "Keep", children=2)], "next-p2")
        library.changes["next-p2"] = ([folder("k", "Keep", "x", children=2)], "d4")

        await sync(connector)

        assert not ({"k", "k1", "kn"} | UNDER_EXCLUDED) & stored(db), "removed within the same run"
        assert token(checkpoints) == "d4"

    async def test_a_failed_store_read_in_the_store_only_walk_holds_the_token_and_the_next_run_lists(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await inner_and_held_files(connector, library, db)
        heal(library)
        out = folder("i", "Inner", children=2)
        add_item(library, out, "")
        library.changes["d4"] = ([out], "d5")
        make = connector._new_folder_places
        failing = {"on": True}

        def places_with_a_failing_store(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            places = make(*args, **kwargs)
            if kwargs.get("stored_only"):
                lookup = places._stored_lookup

                async def stored_record(external_id: str) -> Any:  # noqa: ANN401
                    if failing["on"] and external_id == "k":
                        raise RuntimeError("graph store unavailable")
                    return await lookup(external_id)

                places._stored_lookup = stored_record
            return places

        monkeypatch.setattr(connector, "_new_folder_places", places_with_a_failing_store)
        with pytest.raises(SharePointSyncIncomplete):
            await sync(connector)
        assert token(checkpoints) == "d4", "the page is read again"
        assert "i2" not in stored(db)
        failing["on"] = False

        await sync(connector)

        assert {"i", "i1", "i2"} <= stored(db)
        assert token(checkpoints) == "d5"

    @pytest.mark.parametrize("moved", ["k", "l5"], ids=["keep-moves-out", "a-middle-folder-alone-moves-out"])
    async def test_a_file_added_deep_while_held_comes_back(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any, moved: str,  # noqa: ANN401
    ) -> None:
        deep = deep_folders(library)
        await keep_written_under_excluded_while_held(connector, library, db)
        assert set(deep) <= stored(db)
        new = file("deepnew", "deepnew.pdf", deep[-1])
        add_item(library, new, "/Excluded/Keep/" + "/".join(f"L{n}" for n in range(1, DEPTH + 1)))
        library.changes["d3"] = ([new], "d4")
        await held_sync(connector)
        assert "deepnew" not in stored(db)
        heal(library)
        name = "Keep" if moved == "k" else "L5"
        out = folder(moved, name, children=2)
        add_item(library, out, "")
        library.changes["d4"] = ([out], "d5")

        await sync(connector)

        assert "deepnew" in stored(db)
        assert token(checkpoints) == "d5"


# ---- the listing below a folder, in detail --------------------------------------------------------------------------


class TestListingDetails:
    async def test_a_child_whose_permissions_cannot_be_read_leaves_the_folder_for_the_next_run(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """A new file under a folder moved out cannot be written without its permissions. The folder is not written
        and the token holds, so the next run lists the folder again and writes the file."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        moved = folder("y", "Sub", children=2)
        add_item(library, moved, "")
        library.items["y2"] = file("y2", "y2.pdf", "y")
        library.changes["d1"] = ([moved], "d2")
        access = connector._drive_item_access

        async def unreadable_for_y2(item: Any, *args: object, **kwargs: object) -> Any:  # noqa: ANN401
            if item.id == "y2":
                return None
            return await access(item, *args, **kwargs)

        connector._drive_item_access = unreadable_for_y2
        with pytest.raises(SharePointSyncIncomplete):
            await sync(connector)
        assert "y2" not in stored(db)
        assert "y" not in stored(db) or db.records["y"].is_placeholder
        assert token(checkpoints) == "d1"

        connector._drive_item_access = access
        await sync(connector)
        assert {"y", "y1", "y2"} <= stored(db)
        assert token(checkpoints) == "d2"

    async def test_a_newer_version_delta_reports_after_the_listing_is_written(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """The listing wrote y1 as it was when listed; delta's later report carries a newer eTag, so it is written
        too, and the record ends as the newer one."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        moved = folder("y", "Sub")
        add_item(library, moved, "")
        renamed = file("y1", "y1-renamed.pdf", "y", etag="e2")
        library.changes["d1"] = ([moved, renamed], "d2")

        await sync(connector)

        assert db.records["y1"].record_name == "y1-renamed.pdf"
        assert token(checkpoints) == "d2"

    async def test_folders_the_listing_found_are_placed_without_a_read(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """The children of a folder say where each folder in it is, so placing what is inside reads none of them."""
        add_item(library, folder("m", "Moved", "x", children=2), "/Excluded")
        add_item(library, file("m1", "m1.pdf", "m"), "/Excluded/Moved")
        add_item(library, folder("n", "Nested", "m"), "/Excluded/Moved")
        add_item(library, file("n1", "n1.pdf", "n"), "/Excluded/Moved/Nested")
        set_filter(connector, EXCLUDED)
        await sync(connector)
        moved = folder("m", "Moved", children=2)
        add_item(library, moved, "")
        library.changes["d1"] = ([moved], "d2")
        reads = library.reads("n")

        await sync(connector)

        assert {"m", "m1", "n", "n1"} <= stored(db)
        assert library.reads("n") == reads

    async def test_an_entry_graph_reads_from_another_library_is_not_found(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """The item read has the entry's id, but its parent is in another library: it is not the folder the entry
        names, so the filter holds and the admin is told."""
        await sync(connector)
        elsewhere = {**folder("z", "Elsewhere"), "parentReference": {"driveId": "b!another-library", "id": "r2"}}
        library.api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/z", elsewhere)
        set_filter(connector, EXCLUDED, f"{DRIVE_ID}:z")

        await sync(connector, full=True)

        assert UNDER_EXCLUDED <= stored(db), "held: nothing is removed"
        told = sent(connector, "were not found")
        assert len(told) == 1 and "entry 2" in told[0]["message"]


# ---- the listing under faults and races ---------------------------------------------------------------------------


def nested_moved_out(library: Library) -> None:
    """m (moved out of x to the root) / m1, n / n1, n2, o / o1."""
    tree = {
        "m1": (file("m1", "m1.pdf", "m"), "/Moved"),
        "n": (folder("n", "Nested", "m", children=3), "/Moved"),
        "n1": (file("n1", "n1.pdf", "n"), "/Moved/Nested"),
        "n2": (file("n2", "n2.pdf", "n"), "/Moved/Nested"),
        "o": (folder("o", "Deeper", "n"), "/Moved/Nested"),
        "o1": (file("o1", "o1.pdf", "o"), "/Moved/Nested/Deeper"),
    }
    for item, path in tree.values():
        add_item(library, item, path)


MOVED_TREE = {"m", "m1", "n", "n1", "n2", "o", "o1"}


class TestListingFaults:
    async def test_a_store_failure_after_an_inner_folder_is_written_loses_nothing(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """The inner folder n is written before what is in it. A store failure on n's files: the next run still lists
        n and writes them."""
        set_filter(connector, EXCLUDED)
        add_item(library, folder("m", "Moved", "x", children=2), "/Excluded")
        nested_moved_out(library)
        await sync(connector)
        assert not {"m", "n", "n1", "o1"} & stored(db)
        moved = folder("m", "Moved", children=2)
        add_item(library, moved, "")
        library.changes["d1"] = ([moved], "d2")
        write = db.on_new_records

        async def refuse_n_files(records_with_permissions: list, **kwargs: object) -> None:
            if any(record.external_record_id in {"n1", "n2"} for record, _ in records_with_permissions):
                raise RuntimeError("store refused the write")
            await write(records_with_permissions, **kwargs)

        db.on_new_records = refuse_n_files
        with pytest.raises(SharePointSyncIncomplete):
            await sync(connector)
        assert "m" not in stored(db) or db.records["m"].is_placeholder
        assert token(checkpoints) == "d1"
        db.on_new_records = write
        await sync(connector)
        assert MOVED_TREE <= stored(db)
        assert not UNDER_EXCLUDED & stored(db)
        assert token(checkpoints) == "d2"

    async def test_the_second_page_of_a_listing_failing_falls_back_to_the_library(
        self, connector: SharePointConnector, api: Any, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        library.children_page = 1
        set_filter(connector, EXCLUDED)
        add_item(library, folder("m", "Moved", "x", children=2), "/Excluded")
        nested_moved_out(library)
        await sync(connector)
        moved = folder("m", "Moved", children=2)
        add_item(library, moved, "")
        library.changes["d1"] = ([moved], "d2")
        served = library._children

        def page_two_fails(request: httpx.Request, folder_id: str = "m") -> httpx.Response:
            if library.api.query(request).get("$skiptoken"):
                return graph_error(500, "generalException")
            return served(folder_id, request)

        api.on("GET", Library.children_path("m"), page_two_fails)
        await held_sync(connector)
        assert checkpoints.values_for(f"{SITE_ID}/{DRIVE_ID}") is None, "the library is listed in full next"
        assert not UNDER_EXCLUDED & stored(db)
        api.on("GET", Library.children_path("m"), lambda request: served("m", request))
        await sync(connector)
        assert MOVED_TREE <= stored(db)
        assert not UNDER_EXCLUDED & stored(db)
        assert token(checkpoints) == "d1"

    async def test_an_inner_listing_that_stays_throttled_falls_back_and_admits_nothing_excluded(
        self, connector: SharePointConnector, api: Any, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        add_item(library, folder("m", "Moved", "x", children=2), "/Excluded")
        nested_moved_out(library)
        await sync(connector)
        moved = folder("m", "Moved", children=2)
        add_item(library, moved, "")
        library.changes["d1"] = ([moved], "d2")
        throttled = httpx.Response(429, headers={"Retry-After": "0"},
                                   json={"error": {"code": "TooManyRequests", "message": "slow down"}})
        api.on("GET", Library.children_path("o"), throttled)
        await held_sync(connector)
        assert "o1" not in stored(db)
        assert checkpoints.values_for(f"{SITE_ID}/{DRIVE_ID}") is None
        library.serve("o", read_of(library.items["o"], "/Moved/Nested"))
        await sync(connector)
        assert MOVED_TREE <= stored(db)
        assert not UNDER_EXCLUDED & stored(db)

    async def test_a_folder_listed_as_moved_out_that_is_back_in_by_the_listing_is_gone_next_run(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Delta says y moved to the root; it is back under x by the next delta. y and y1 are written for one run
        (declared limit), and both go in the next."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        library.changes["d1"] = ([folder("y", "Sub")], "d2")
        library.changes["d2"] = ([folder("y", "Sub", "x")], "d3")
        await sync(connector)

        await sync(connector)

        assert not {"y", "y1"} & stored(db)


# ---- an entry in another letter case, and a mark that cannot be read while held ------------------------------------


class TestLetterCaseEverywhere:
    @pytest.mark.parametrize("mode", MODES)
    async def test_an_entry_in_upper_case_is_out_in_every_reindex_mode_once_applied(
        self, connector: SharePointConnector, api: Any, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        await reindexed_world(connector, db)
        typed = f"{DRIVE_ID.upper()}:X"
        api.on("GET", f"/v1.0/drives/{DRIVE_ID.upper()}/items/X", read_of(*TREE["x"]))
        set_filter(connector, typed)
        connector.config_service.values[MARK] = {
            "applied": matched_as_placed(FolderIdScope(frozenset({typed}), exclude=True)).key()}
        connector.sync_filters = FilterCollection()

        await run_reindex(connector, db, mode, ["k1", "x1", "y1"])

        assert "x1" not in published(db) and "y1" not in published(db)

    async def test_an_entry_in_upper_case_leaves_the_folder_out_of_the_sync(
        self, connector: SharePointConnector, api: Any, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        await sync(connector)
        typed = f"{DRIVE_ID.upper()}:X"
        api.on("GET", f"/v1.0/drives/{DRIVE_ID.upper()}/items/X", read_of(*TREE["x"]))
        set_filter(connector, typed)
        library.items["x2"] = file("x2", "x2.pdf", "y")
        library.changes["d1"] = ([library.items["x2"]], "d2")
        await sync(connector)
        assert "x2" not in stored(db), "new content under the folder typed in upper case is left out"
        await sync(connector, full=True)
        assert not {*UNDER_EXCLUDED, "x2"} & stored(db)


class TestMarkUnreadableWhileHeld:
    async def test_a_held_run_whose_mark_cannot_be_read_writes_nothing(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, EXCLUDED)
        await sync(connector)
        library.serve("x", graph_error(503, "serviceNotAvailable"))
        library.changes["d1"] = ([folder("k", "Keep", "x")], "d2")
        batches = len(db.record_batches)
        read = connector.config_service.get_config

        async def mark_unreadable(path: str, *args: object, **kwargs: object) -> object:
            if path == MARK:
                raise ConnectionError("kv down")
            return await read(path, *args, **kwargs)

        connector.config_service.get_config = mark_unreadable
        with pytest.raises(FilterSettingsUnavailableError):
            await sync(connector)
        assert len(db.record_batches) == batches


KEEP = f"{DRIVE_ID}:k"
# Every item of the library world, as stored with no filter.
EVERYTHING = {ROOT_RECORD, "k", "k1", "x", "x1", "y", "y1", "t1"}


class TestRootAndZero:
    async def test_the_library_root_as_the_chosen_folder_keeps_everything(
        self, connector: Any, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        await included(connector, f"{DRIVE_ID}:{ROOT}")
        assert stored(db) == EVERYTHING
        assert db.deleted == []
        assert sent(connector, "were not found") == []

    async def test_in_with_zero_values_is_no_filter(self, connector: Any, db: Any) -> None:  # noqa: ANN401
        await sync(connector)
        set_filter(connector, operator="in")
        await sync(connector, full=True)
        assert stored(db) == EVERYTHING and db.deleted == []


class TestPagesUnderIn:
    async def test_pages_stay_under_in(self, connector: Any, api: Any, db: Any) -> None:  # noqa: ANN401
        """Pages are kept under In, as the field's description says."""
        api.on("GET", PAGES, page([{"id": "pg1", "name": "home.aspx", "title": "Home", "eTag": "pe1",
                                    "webUrl": f"{SITE_URL}/SitePages/home.aspx", "createdDateTime": CREATED,
                                    "lastModifiedDateTime": MODIFIED, "createdBy": {"user": {"displayName": "Ana"}}}]))
        await included(connector, SUB)
        assert "pg1" in stored(db)


class TestUnknownBecomesKnown:
    async def test_an_unknown_value_that_becomes_a_folder_applies_and_removes_once(
        self, connector: Any, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        library.serve("later", graph_error(404, "itemNotFound"))
        await sync(connector)
        set_filter(connector, SUB, f"{DRIVE_ID}:later", operator="in")
        await sync(connector, full=True)
        assert stored(db) == EVERYTHING and db.deleted == []
        assert len(sent(connector, "were not found")) == 1

        later = folder("later", "Later")
        later_file = file("l1", "l1.pdf", "later")
        add_item(library, later, "")
        add_item(library, later_file, "/Later")
        library.changes["d1"] = ([later, later_file], "d2")
        await sync(connector)
        await sync(connector)
        deleted_once = list(db.deleted)
        await sync(connector, full=True)
        await sync(connector)

        assert stored(db) == {ROOT_RECORD, "x", "y", "y1", "later", "l1"}
        assert len(deleted_once) == len(set(deleted_once))
        assert len(db.deleted) == len(set(db.deleted)), db.deleted
        assert connector.config_service.values[MARK]["applied"] is not None


class TestOperatorSwitch:
    async def test_in_then_not_in_then_in(self, connector: Any, library: Library, db: Any) -> None:  # noqa: ANN401
        await included(connector, SUB)
        assert stored(db) == {ROOT_RECORD, "x", "y", "y1"}
        set_filter(connector, SUB, operator="not_in")
        await sync(connector, full=True)
        assert stored(db) == EVERYTHING - UNDER_SUB
        set_filter(connector, SUB, operator="in")
        await sync(connector, full=True)
        assert stored(db) == {ROOT_RECORD, "x", "y", "y1"}

    async def test_values_added_then_removed(self, connector: Any, library: Library, db: Any) -> None:  # noqa: ANN401
        await included(connector, SUB)
        set_filter(connector, SUB, KEEP, operator="in")
        await sync(connector, full=True)
        assert stored(db) == {ROOT_RECORD, "x", "y", "y1", "k", "k1"}
        set_filter(connector, KEEP, operator="in")
        await sync(connector, full=True)
        assert stored(db) == {ROOT_RECORD, "k", "k1"}


class TestChosenFolderMoves:
    @pytest.mark.xfail(strict=True, reason="a folder kept only above a chosen folder that moved away stays until a "
                       "full sync: only that folder's record, with its own access; its other content was never stored")
    async def test_old_parent_of_a_moved_chosen_folder_goes_without_a_full_sync(
        self, connector: Any, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """In [Sub]; Sub moves to the library root. Excluded (x) was kept only as the folder above Sub. Delta
        reports Sub alone: x goes before the next full sync."""
        set_filter(connector, SUB, operator="in")
        await sync(connector)
        moved = folder("y", "Sub")
        add_item(library, moved, "")
        library.changes["d1"] = ([moved], "d2")
        await sync(connector)
        await sync(connector)
        assert stored(db) == {ROOT_RECORD, "y", "y1"}, sorted(stored(db))

    @pytest.mark.xfail(strict=True, reason="the new folder above a moved chosen folder is written by the next "
                       "full sync; until then the chosen folder hangs under a placeholder")
    async def test_new_parent_of_a_moved_chosen_folder_is_written_without_a_full_sync(
        self, connector: Any, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, SUB, operator="in")
        await sync(connector)
        moved = folder("y", "Sub", "k")
        add_item(library, moved, "/Keep")
        library.changes["d1"] = ([moved], "d2")
        await sync(connector)
        await sync(connector)
        assert "k" in stored(db) and "k1" not in stored(db), sorted(stored(db))

    async def test_chosen_folder_moved_under_another_chosen_folder(
        self, connector: Any, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        await included(connector, SUB, KEEP)
        moved = folder("y", "Sub", "k")
        add_item(library, moved, "/Keep")
        library.changes["d1"] = ([moved], "d2")
        await sync(connector)
        assert {"k", "k1", "y", "y1"} <= stored(db) and "x1" not in stored(db)
        await sync(connector, full=True)
        assert stored(db) == {ROOT_RECORD, "k", "k1", "y", "y1"}

    async def test_nested_inner_moved_out_of_the_outer_chosen_folder(
        self, connector: Any, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        with_inner(library)
        await included(connector, EXCLUDED, INNER)
        moved = folder("n", "Inner", "k")
        add_item(library, moved, "/Keep")
        library.changes["d1"] = ([moved], "d2")
        await sync(connector)
        assert {"n", "n1"} <= stored(db) and "k1" not in stored(db)
        assert {"x", "x1", "y", "y1", "y2"} <= stored(db)

    async def test_chosen_folder_deleted_then_restored(
        self, connector: Any, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        set_filter(connector, SUB, operator="in")
        await sync(connector)
        sub, y1 = library.items["y"], library.items["y1"]
        library.serve("y", graph_error(404, "itemNotFound"))
        library.items.pop("y")
        library.items.pop("y1")
        library.changes["d1"] = ([{**folder("y", "Sub", "x"), "deleted": {"state": "deleted"}},
                                  {**file("y1", "y1.pdf", "y"), "deleted": {"state": "deleted"}}], "d2")
        await sync(connector)
        assert not UNDER_SUB & stored(db)

        add_item(library, sub, "/Excluded")
        add_item(library, y1, "/Excluded/Sub")
        library.changes["d2"] = ([sub, y1], "d3")
        await sync(connector)
        await sync(connector)
        await sync(connector, full=True)

        assert stored(db) == {ROOT_RECORD, "x", "y", "y1"}
        assert connector.config_service.values[MARK]["applied"] is not None


class TestReindexUnderIn:
    @pytest.mark.parametrize("mode", MODES)
    async def test_reindex_under_in_publishes_nothing_out_of_scope_including_the_folder_above(
        self, connector: Any, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        await sync(connector)
        for record in db.records.values():
            record.org_id, record.indexing_status = db.org_id, ProgressStatus.QUEUED.value
        set_filter(connector, SUB, operator="in")
        connector.config_service.values[MARK] = {"applied": connector.folder_scope(connector.sync_filters).key()}
        connector.sync_filters = FilterCollection()

        await run_reindex(connector, db, mode, ["k1", "t1", "x1", "y1"])

        assert not {"k1", "t1", "x1"} & set(published(db)), published(db)

    @pytest.mark.parametrize("mode", MODES)
    async def test_reindex_while_held_publishes_nothing_new_outside(
        self, connector: Any, library: Library, db: Any, mode: str,  # noqa: ANN401
    ) -> None:
        library.serve("missing", graph_error(404, "itemNotFound"))
        await sync(connector)
        for record in db.records.values():
            record.org_id, record.indexing_status = db.org_id, ProgressStatus.QUEUED.value
        set_filter(connector, SUB, f"{DRIVE_ID}:missing", operator="in")
        connector.sync_filters = FilterCollection()

        await run_reindex(connector, db, mode, ["k1", "t1", "x1", "y1"])

        # Held: nothing is removed; what may be outside is not published either (unsure).
        assert not {"k1", "t1", "x1"} & set(published(db)), published(db)


class TestChosenFolderInALibraryNotSynced:
    """An In entry naming a folder of a library this connector does not sync is found (SharePoint reads it): the
    filter applies, so what it leaves out goes, and the admin is told once which entry adds nothing and how much was
    removed, never only that content was removed."""

    @staticmethod
    def other_library(api: Any) -> str:  # noqa: ANN401
        other = "b!other-drive"
        api.on("GET", f"/v1.0/drives/{other}/items/z", {
            "id": "z", "name": "Elsewhere", "eTag": "e-z", "size": 0, "webUrl": f"{SITE_URL}/Other/Elsewhere",
            "createdDateTime": CREATED, "lastModifiedDateTime": MODIFIED, "folder": {"childCount": 0},
            "parentReference": {"driveId": other, "id": "other-root", "path": f"/drives/{other}/root:"},
        })
        api.on("GET", f"/v1.0/drives/{other}/items/other-root", {
            "id": "other-root", "name": "root", "root": {}, "folder": {"childCount": 1},
            "parentReference": {"driveId": other},
        })
        return f"{other}:z"

    async def test_only_such_an_entry_removes_what_it_leaves_out_and_says_why(
        self, connector: Any, api: Any, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        await included(connector, self.other_library(api))

        assert stored(db) <= {ROOT_RECORD}
        [told] = sent(connector, "libraries not synced")
        assert "entry 1 (b!other-drive:z) is a folder of a library or site this connector does not sync" in told["message"]
        assert f"{len(EVERYTHING) - len(stored(db))} item(s) synced before were removed" in told["message"]
        assert sent(connector, "leaves out was removed") == []
        assert sent(connector, "were not found") == []
        assert connector.config_service.values[MARK]["applied"] is not None

        await sync(connector)
        await sync(connector, full=True)

        assert len(sent(connector, "libraries not synced")) == 1

    async def test_with_a_folder_of_a_synced_library_that_folder_is_kept(
        self, connector: Any, api: Any, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        await included(connector, SUB, self.other_library(api))

        assert stored(db) == {ROOT_RECORD, "x", "y", "y1"}
        [told] = sent(connector, "libraries not synced")
        assert "entry 2 (b!other-drive:z)" in told["message"] and "entry 1" not in told["message"]

    async def test_removing_the_entry_and_adding_it_back_tells_again(
        self, connector: Any, api: Any, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        other = self.other_library(api)
        await included(connector, SUB, other)
        set_filter(connector, SUB, operator="in")
        await sync(connector, full=True)
        set_filter(connector, SUB, other, operator="in")
        await sync(connector, full=True)

        assert len(sent(connector, "libraries not synced")) == 2

    async def test_a_second_such_entry_added_later_is_told_on_its_own(
        self, connector: Any, api: Any, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        other = self.other_library(api)
        api.on("GET", "/v1.0/drives/b!other-drive/items/w", {
            "id": "w", "name": "Further", "eTag": "e-w", "size": 0, "webUrl": f"{SITE_URL}/Other/Further",
            "createdDateTime": CREATED, "lastModifiedDateTime": MODIFIED, "folder": {"childCount": 0},
            "parentReference": {"driveId": "b!other-drive", "id": "other-root", "path": "/drives/b!other-drive/root:"},
        })
        await included(connector, SUB, other)
        set_filter(connector, SUB, other, "b!other-drive:w", operator="in")
        await sync(connector, full=True)
        await sync(connector, full=True)

        first, second = sent(connector, "libraries not synced")
        assert "entry 2 (b!other-drive:z)" in first["message"]
        assert "entry 3 (b!other-drive:w)" in second["message"] and "entry 2" not in second["message"]
