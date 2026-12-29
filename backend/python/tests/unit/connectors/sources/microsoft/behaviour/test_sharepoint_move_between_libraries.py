"""SharePoint Online: a file or folder that moves to another library of its site is found where it is now.

It keeps its item id, and so does everything in it. The library it went to names each item as changed, the one it left
names the same ids as deleted, and a sync reads the libraries one after the other, whichever comes first.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

import pytest
from aiolimiter import AsyncLimiter
from ms_graph_fakes import (
    GRAPH,
    FakeCheckpointStore,
    FakeRecordsDb,
    MicrosoftCloudStub,
    graph_error,
    json_response,
    page,
)
from sharepoint_behaviour_fakes import (
    SITE_ID,
    WEB_REST,
    delta_path,
    drive_path,
    drive_payload,
    file_item,
    ready_connector,
    rest_results,
    role_assignment,
    root_item,
    route_sharepoint_http,
    serve_item,
    serve_library_permissions,
    serve_site_pages_permissions,
    site_payload,
    sp_user,
)

from app.connectors.sources.microsoft.sharepoint_online.sync_health import (
    SharePointSyncIncomplete,
)

if TYPE_CHECKING:
    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

LIBRARIES = DOCS, PLANS, ARCHIVE = "b!docs", "b!plans", "b!archive"  # in the order a sync reads them
ROOT = "root-1"  # the libraries of a site share the id of their root folder


class Company:
    """A site with its libraries: where each item is, and what the next change list of each library names."""

    def __init__(self, api: MicrosoftCloudStub) -> None:
        self.api = api
        self.places: dict[str, tuple[str, str | None]] = {}  # item: its library, and the folder it is in
        self.versions: dict[str, int] = {}
        self.changes: dict[str, dict[str, dict]] = {drive: {} for drive in LIBRARIES}
        self.unreadable: set[str] = set()
        for drive in LIBRARIES:
            api.on("GET", f"/v1.0/drives/{drive}/root", self._root(drive))
            serve_library_permissions(api, drive_id=drive)
            api.on("GET", delta_path(drive), lambda request, drive=drive: self._delta(drive, request))

    @staticmethod
    def _root(drive: str) -> dict:
        return {**root_item(), "id": ROOT, "parentReference": {"driveId": drive}}

    def _item(self, item: str) -> dict:
        drive, folder = self.places[item]
        answer = file_item(item, f"{item}.pdf", etag=f"{item},{self.versions[item]}", parent_id=folder or ROOT)
        answer["parentReference"] = {"driveId": drive, "id": folder or ROOT}  # Graph's change list has no path
        if item.startswith("folder"):
            answer |= {"name": item, "folder": {"childCount": 1}}
            del answer["file"]
        return answer

    def _delta(self, drive: str, request: object) -> object:
        if drive in self.unreadable:
            return graph_error(403, "accessDenied")
        named = self.changes[drive]
        if self.api.query(request).get("token") is None:
            named = {item: self._item(item) for item, (where, _) in self.places.items() if where == drive}
        self.changes[drive] = {}
        link = f"{GRAPH}/sites/{SITE_ID}/drives/{drive}/root/delta?token=next"
        return json_response(page([self._root(drive), *named.values()], delta_link=link))

    def add(self, item: str, drive: str, folder: str | None = None) -> None:
        self.places[item] = (drive, folder)
        self.versions.setdefault(item, 1)
        serve_item(self.api, item, [], drive_id=drive)
        self.changes[drive][item] = self._item(item)

    def _with_content(self, item: str) -> list[str]:
        return [item, *[c for inside, (_, folder) in self.places.items() if folder == item for c in self._with_content(inside)]]

    def move(self, item: str, drive: str, *, same_etags: bool = False) -> None:
        for moved in self._with_content(item):
            old, folder = self.places[moved]
            self.changes[old][moved] = {"id": moved, "deleted": {"state": "deleted"}, "parentReference": {"driveId": old}}
            self.versions[moved] += 0 if same_etags else 1
            self.add(moved, drive, None if moved == item else folder)

    def delete(self, item: str) -> None:
        for gone in self._with_content(item):
            drive, _ = self.places.pop(gone)
            self.changes[drive][gone] = {"id": gone, "deleted": {"state": "deleted"}, "parentReference": {"driveId": drive}}


@pytest.fixture(autouse=True)
def no_pace(monkeypatch: pytest.MonkeyPatch) -> None:
    """The connector's own requests a second are not what these tests are about."""
    async def at_once(*_: object) -> None:
        return None

    monkeypatch.setattr("app.sources.client.resilience.ResiliencePolicy.acquire", at_once)
    monkeypatch.setattr(AsyncLimiter, "acquire", at_once)


@pytest.fixture
def company(cloud: MicrosoftCloudStub, monkeypatch: pytest.MonkeyPatch) -> Company:
    route_sharepoint_http(monkeypatch, cloud)
    cloud.on("GET", "/v1.0/users", page([{"id": "u1", "displayName": "Ana", "mail": "ana@contoso.com", "accountEnabled": True}], count=1))
    cloud.on("GET", "/v1.0/groups", page([]))
    cloud.on("GET", "/v1.0/groups/delta", page([], delta_link=f"{GRAPH}/groups/delta?$deltatoken=g1"))
    cloud.on("GET", "/v1.0/sites", page([]))
    cloud.on("GET", f"/v1.0/sites/{SITE_ID}", site_payload())
    cloud.on("GET", f"/v1.0/sites/{SITE_ID}/sites", page([]))
    cloud.on("GET", f"/v1.0/sites/{SITE_ID}/pages", page([]))
    cloud.on("GET", f"{WEB_REST}/sitegroups", rest_results())
    cloud.on("GET", f"{WEB_REST}/roleassignments", rest_results(role_assignment(sp_user(11, "ana@contoso.com"), "Read")))
    cloud.on("GET", drive_path(), page([drive_payload(drive, drive.removeprefix("b!")) for drive in LIBRARIES]))
    serve_site_pages_permissions(cloud)
    return Company(cloud)


@pytest.fixture
async def connector(company: Company, db: FakeRecordsDb, checkpoints: FakeCheckpointStore) -> SharePointConnector:
    db.keep_trash()
    return await ready_connector(company.api, db, checkpoints)


async def sync(connector: SharePointConnector) -> bool:
    """One normal sync; whether it could read everything."""
    with contextlib.suppress(SharePointSyncIncomplete):
        await connector.run_sync()
    return connector._health.complete


def assert_found_where_it_is(db: FakeRecordsDb, company: Company) -> None:
    stored = {
        item: (record.external_record_group_id, record.parent_external_record_id)
        for item, record in db.records.items() if ":root:" not in item
    }
    assert stored == {item: (drive, folder or f"{drive}:root:{ROOT}") for item, (drive, folder) in company.places.items()}


ORDERS = pytest.mark.parametrize(
    ("old", "new"), [(ARCHIVE, DOCS), (DOCS, ARCHIVE)], ids=["its new library is read first", "its old library is read first"],
)
ETAGS = pytest.mark.parametrize("same_etags", [False, True], ids=["new eTags", "the same eTags"])


@ORDERS
@ETAGS
async def test_a_file_and_a_folder_with_its_content_are_found_in_their_new_library(
    connector, company, db, old, new, same_etags,
) -> None:
    company.add("file", old)
    company.add("folder", old)
    company.add("inside", old, "folder")
    company.add("folder-in-it", old, "folder")
    company.add("deep", old, "folder-in-it")
    company.add("stays", old)
    assert await sync(connector)
    assert_found_where_it_is(db, company)

    company.move("file", new, same_etags=same_etags)
    company.move("folder", new, same_etags=same_etags)
    assert await sync(connector)
    assert_found_where_it_is(db, company)

    assert await sync(connector)
    assert_found_where_it_is(db, company)


@ORDERS
@ETAGS
async def test_what_is_deleted_after_it_moved_is_gone(connector, company, db, old, new, same_etags) -> None:
    for item in ("at once", "a sync later", "folder"):
        company.add(item, old)
    company.add("inside", old, "folder")
    assert await sync(connector)

    for item in ("at once", "a sync later", "folder"):
        company.move(item, new, same_etags=same_etags)
    company.delete("at once")
    assert await sync(connector)
    assert set(db.records) >= {"a sync later", "inside"}
    assert_found_where_it_is(db, company)

    company.delete("a sync later")
    company.delete("inside")
    assert await sync(connector)
    assert_found_where_it_is(db, company)


async def test_a_file_that_moves_twice_between_two_syncs_is_found_where_it_ends(connector, company, db) -> None:
    for item in ("onwards", "there and back"):
        company.add(item, PLANS)
    assert await sync(connector)

    company.move("onwards", DOCS)
    company.move("onwards", ARCHIVE)
    company.move("there and back", DOCS)
    company.move("there and back", PLANS)
    assert await sync(connector)

    assert_found_where_it_is(db, company)


async def test_a_library_that_names_the_move_a_sync_later_takes_nothing(connector, company, db) -> None:
    company.add("file", DOCS)
    assert await sync(connector)

    company.move("file", ARCHIVE)
    company.unreadable = {DOCS}
    assert not await sync(connector)
    assert_found_where_it_is(db, company)

    company.unreadable = set()
    assert await sync(connector)
    assert_found_where_it_is(db, company)
