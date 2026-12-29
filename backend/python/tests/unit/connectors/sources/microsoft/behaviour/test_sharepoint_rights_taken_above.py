"""SharePoint Online: who is taken off a site, a library or a folder loses everything below it.

SharePoint takes such a person or group off what has rights of its own below that part, too. Graph's change list names a
folder alone, and nothing at all for a library or a site, so what is below must be read again without being named.

Two ways lead there. Every sync compares who holds rights on each such item with what the last one saw. Where SharePoint
refuses that request, the sync compares the holders of the site, the library and each named folder, and reads what is
below one that lost somebody. The tests run both ways.
"""

from __future__ import annotations

import asyncio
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
    CREATED,
    DRIVE_ID,
    LIBRARY_REST,
    LIST_ID,
    ROOT_ITEM_ID,
    SITE_ID,
    SITE_PAGES_REST,
    SITE_URL,
    WEB_REST,
    delta_path,
    delta_url,
    drive_path,
    drive_payload,
    file_item,
    guid_etag,
    ready_connector,
    rest_body,
    rest_results,
    role_assignment,
    root_item,
    route_sharepoint_http,
    serve_item,
    serve_library_permissions,
    site_payload,
    sp_group,
    sp_user,
)

from app.connectors.core.base.data_store import graph_data_store
from app.connectors.sources.microsoft.sharepoint_online.everyone_groups import (
    everyone_group_for_claim,
)
from app.connectors.sources.microsoft.sharepoint_online.sync_health import (
    SharePointSyncIncomplete,
)
from app.ee.permission_sync import sharepoint_online
from app.ee.permission_sync.sharepoint_online import OWED_RIGHTS_SYNC_POINT_KEY
from app.services.graph_db.arango.arango_http_client import ArangoQueryError

if TYPE_CHECKING:
    import httpx

    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

ANA, BEN, MEMBERS, EVERYONE = "ana@contoso.com", "ben@contoso.com", "members", "everyone"
EVERYONE_CLAIM = "c:0-.f|rolemanager|spo-grid-all-users/00000000-0000-0000-0000-000000000000"
LINK = "a sharing link"
PRINCIPALS = {
    ANA: sp_user(11, ANA), BEN: sp_user(12, BEN), MEMBERS: sp_group(5, "Members"),
    EVERYONE: {"PrincipalType": 4, "Id": 9, "Title": "Everyone except external users", "LoginName": EVERYONE_CLAIM},
}
STORED_AS = {ANA: ANA, BEN: BEN, MEMBERS: f"{SITE_ID}-5", EVERYONE: everyone_group_for_claim(EVERYONE_CLAIM)}
ALL = frozenset(PRINCIPALS)
PRINCIPALS[LINK] = sp_group(31, "SharingLinks.0f6e.OrganizationView.9a1b")
PAGE_ID = "a1b2c3d4-0000-4000-9000-000000000001"
# What SharePoint says of a list that shows its readers all that is in it.
NO_DRAFTS = {"EnableMinorVersions": False, "EnableModeration": False, "DraftVersionVisibility": 0}


class SharePoint:
    """A site with one page and one library, as SharePoint and Graph answer for them. ``rights``: the parts that have
    rights of their own; any other part takes those of the part above it. ``changes``: the pages of the next change list."""

    def __init__(self, api: MicrosoftCloudStub) -> None:
        self.api = api
        self.above = {"library": "site"}
        self.rights: dict[str, set[str]] = {"site": set(ALL)}
        self.changes: list[list[str]] = []
        self.refused: set[str] = set()
        self.longest_filter = 100  # items one request may ask the role assignments of; 0: such a request is refused
        self.refusal = 500  # as above the list view threshold; 429 and 503 when it is busy
        self.not_answered: set[str] = set()
        self.shared_below: set[str] = set()
        self.blocked: set[str] = set()  # accounts that cannot sign in; SharePoint keeps their rights
        self.limited: dict[str, set[str]] = {}  # who holds Limited Access alone on a part
        self._numbers: dict[str, int] = {}
        api.on("GET", "/v1.0/users", lambda _: json_response(page([
            {"id": f"u-{email}", "displayName": email, "mail": email, "accountEnabled": email not in self.blocked}
            for email in (ANA, BEN)], count=2)))
        api.on("GET", f"{WEB_REST}/roleassignments", lambda _: self._holders("site"))
        api.on("GET", LIBRARY_REST, lambda _: json_response(
            rest_body({"Id": LIST_ID, "HasUniqueRoleAssignments": "library" in self.rights, **NO_DRAFTS})))
        api.on("GET", f"{LIBRARY_REST}/roleassignments", lambda _: self._holders("library"))
        api.on("GET", f"{LIBRARY_REST}/items", self._list_items)
        api.on("GET", delta_path(), self._delta)
        api.on("GET", f"/v1.0/sites/{SITE_ID}/pages", page([{
            "@odata.type": "#microsoft.graph.sitePage", "id": PAGE_ID, "name": "news.aspx", "title": "News", "eTag": "p1",
            "webUrl": f"{SITE_URL}/SitePages/news.aspx", "createdDateTime": CREATED, "lastModifiedDateTime": CREATED}]))
        api.on("GET", SITE_PAGES_REST, rest_body({"HasUniqueRoleAssignments": False, **NO_DRAFTS}))
        api.on("GET", f"{SITE_PAGES_REST}/items", rest_results(
            {"Id": 1, "UniqueId": PAGE_ID, "HasUniqueRoleAssignments": True, "FileRef": "/sites/eng/SitePages/news.aspx"}))
        api.on("GET", f"{SITE_PAGES_REST}/items(1)/roleassignments", lambda _: self._holders(PAGE_ID))
        self.above[PAGE_ID], self.rights[PAGE_ID] = "site", set(ALL)

    @property
    def items(self) -> list[str]:
        return list(self._numbers)

    def add(self, item: str, *, to: str, own: bool = False) -> None:
        self.above[item] = to
        self._numbers[item] = number = len(self._numbers) + 1
        if own:
            self.rights[item] = set(ALL)
        serve_item(self.api, item, [])
        self.api.on("GET", f"{LIBRARY_REST}/items({number})/roleassignments", lambda _: self._holders(item))

    def unique_id(self, item: str) -> str:
        return f"a1b2c3d4-0000-4000-8000-{self._numbers[item]:012d}"

    def is_in(self, part: str, item: str) -> bool:
        while item != part and item in self.above:
            item = self.above[item]
        return item == part

    def holders(self, part: str) -> set[str]:
        while part not in self.rights:
            part = self.above[part]
        return self.rights[part]

    def take_off(self, who: str, part: str) -> None:
        """Off the part and all below it; the change list names the folder."""
        for item, rights in self.rights.items():
            if self.is_in(part, item):
                rights.discard(who)
        self.changes = [[part]] if part in self._numbers else []

    def comparisons(self) -> list[int]:
        """How many items each request for their role assignments named."""
        asked = [self.api.query(call).get("$filter") for call in self.api.calls("GET", f"{LIBRARY_REST}/items")]
        return [named.count("Id eq") for named in asked if named]

    def reads_of(self, item: str) -> int:
        return len(self.api.calls("GET", f"{LIBRARY_REST}/items({self._numbers[item]})/roleassignments"))

    def drive_item(self, item: str) -> dict:
        above = self.above[item]
        answer = file_item(item, f"{item}.pdf", etag=guid_etag(self.unique_id(item)),
                           parent_id=ROOT_ITEM_ID if above == "library" else above)
        del answer["parentReference"]["path"]  # as in Graph's change list
        if item.startswith("folder"):
            answer |= {"name": item, "folder": {"childCount": 1}}
            del answer["file"]
        elif item == "notebook":
            answer |= {"name": item, "package": {"type": "oneNote"}}
            del answer["file"]
        return answer

    def _list_items(self, request: httpx.Request) -> httpx.Response:
        """The library's items, or with ``$filter`` the named ones with who holds which roles on them, as SharePoint
        answers it: also for one that inherits, and with Limited Access for whom something below is shared with."""
        named = self.api.query(request).get("$filter")
        if named is None:
            return json_response(rest_results(*[
                {"Id": self._numbers[item], "UniqueId": self.unique_id(item), "HasUniqueRoleAssignments": item in self.rights}
                for item in self.items]))
        numbers = {int(condition.removeprefix("Id eq ")) for condition in named.split(" or ")}
        if len(numbers) > self.longest_filter:
            return json_response({"error": "SPQueryThrottledException"}, self.refusal, headers={"Retry-After": "0"})
        return json_response(rest_results(*[{"Id": number, "RoleAssignments": {"results": [
            {"PrincipalId": PRINCIPALS[who]["Id"], "RoleDefinitionBindings": {"results": [{"Id": 1073741826}]}}
            for who in sorted(self.holders(item))
        ] + [
            {"PrincipalId": 99, "RoleDefinitionBindings": {"results": [{"Id": 1073741825}]}} for _ in self.shared_below & {item}
        ]}} for item, number in self._numbers.items() if number in numbers and item not in self.not_answered]))

    def _holders(self, part: str) -> httpx.Response:
        if part in self.refused:
            return json_response({"error": "busy"}, 500)
        return json_response(rest_results(
            *[role_assignment(PRINCIPALS[who], "Read") for who in sorted(self.holders(part))],
            *[role_assignment(PRINCIPALS[who], "Limited Access") for who in sorted(self.limited.get(part, ()))]))

    def _delta(self, request: httpx.Request) -> httpx.Response:
        if self.api.query(request).get("token") is None:
            named, self.changes = [root_item(), *map(self.drive_item, self.items)], []
        else:
            named = [self.drive_item(item) for item in (self.changes.pop(0) if self.changes else [])]
        link = {"next_link": delta_url("next")} if self.changes else {"delta_link": delta_url("last")}
        return json_response(page(named, **link))


@pytest.fixture(autouse=True)
def no_pace(monkeypatch: pytest.MonkeyPatch) -> None:
    """The connector's own requests a second are not what these tests are about."""
    async def at_once(*_: object) -> None:
        return None

    monkeypatch.setattr("app.sources.client.resilience.ResiliencePolicy.acquire", at_once)
    monkeypatch.setattr(AsyncLimiter, "acquire", at_once)


@pytest.fixture
def api(cloud: MicrosoftCloudStub, monkeypatch: pytest.MonkeyPatch) -> MicrosoftCloudStub:
    route_sharepoint_http(monkeypatch, cloud)
    cloud.on("GET", "/v1.0/groups", page([]))
    cloud.on("GET", "/v1.0/groups/delta", page([], delta_link=f"{GRAPH}/groups/delta?$deltatoken=g1"))
    cloud.on("GET", "/v1.0/sites", page([]))
    cloud.on("GET", f"/v1.0/sites/{SITE_ID}", site_payload())
    cloud.on("GET", f"/v1.0/sites/{SITE_ID}/sites", page([]))
    cloud.on("GET", f"{WEB_REST}/sitegroups", rest_results(PRINCIPALS[MEMBERS]))
    cloud.on("GET", f"{WEB_REST}/sitegroups/GetById(5)/users", rest_results(PRINCIPALS[ANA]))
    cloud.on("GET", drive_path(), page([drive_payload()]))
    cloud.on("GET", f"/v1.0/drives/{DRIVE_ID}/root", root_item())
    serve_library_permissions(cloud)
    return cloud


@pytest.fixture(params=[100, 0], ids=["items compared", "comparison refused"])
def sharepoint(api: MicrosoftCloudStub, request: pytest.FixtureRequest) -> SharePoint:
    sharepoint = SharePoint(api)
    sharepoint.longest_filter = request.param
    sharepoint.add("folder", to="library", own=True)
    sharepoint.add("named", to="folder", own=True)
    sharepoint.add("inherits", to="folder")
    sharepoint.add("folder-below", to="folder", own=True)
    sharepoint.add("deep", to="folder-below", own=True)
    sharepoint.add("deep-inherits", to="folder-below")
    sharepoint.add("folder-plain", to="folder")
    sharepoint.add("under-plain", to="folder-plain", own=True)
    sharepoint.add("notebook", to="folder")  # is not stored itself
    sharepoint.add("section", to="notebook", own=True)
    sharepoint.add("folder-beside", to="library", own=True)
    sharepoint.add("beside", to="folder-beside", own=True)
    sharepoint.add("loose", to="library", own=True)
    return sharepoint


@pytest.fixture
async def connector(
    api: MicrosoftCloudStub, db: FakeRecordsDb, checkpoints: FakeCheckpointStore, sharepoint: SharePoint,
) -> SharePointConnector:
    connector = await ready_connector(api, db, checkpoints)
    assert await sync(connector)
    assert_as_in_sharepoint(db, sharepoint)
    assert {sharepoint.reads_of(item) for item in sharepoint.rights if item in sharepoint.items} == {1}, "each item once"
    remember_inheritance(db, checkpoints)
    api.requests.clear()
    db.permission_updates.clear()
    return connector


async def sync(connector: SharePointConnector) -> bool:
    """One normal sync; whether it could read everything."""
    with contextlib.suppress(SharePointSyncIncomplete):
        await connector.run_sync()
    return connector._health.complete


def remember_inheritance(db: FakeRecordsDb, checkpoints: FakeCheckpointStore) -> None:
    """The inherit edges as the writes left them, where the connector asks for a stored one."""
    checkpoints.inheriting = {f"records/{db.records[item].id}" for item, inherits in db.inherit_edges.items() if inherits}


def who_reads(db: FakeRecordsDb, item: str) -> set[str]:
    """Whom a stored item opens to: its own grants, else those of the folder, library or site it inherits from."""
    record = db.records[item]
    while db.inherit_edges[record.external_record_id] and record.parent_external_record_id:
        record = db.records[record.parent_external_record_id]
    grants, group_id = db.record_permissions[record.external_record_id], record.external_record_group_id
    inherits = db.inherit_edges[record.external_record_id]
    while inherits:
        group = db.record_groups[group_id]
        grants, inherits, group_id = db.record_group_permissions[group_id], group.inherit_permissions, group.parent_external_group_id
        inherits = inherits and group_id is not None
    return {grant.email or grant.external_id for grant in grants}


def read_again(sharepoint: SharePoint) -> set[str]:
    """The items whose rights were asked for, without "section": its notebook is not stored, so where it lies is not
    known, and it is read whenever something in the library is."""
    return {item for item in sharepoint.items if sharepoint.reads_of(item)} - {"section"}


def assert_as_in_sharepoint(db: FakeRecordsDb, sharepoint: SharePoint) -> None:
    stored = {item: who_reads(db, item) for item in [*sharepoint.items, PAGE_ID] if item != "notebook"}
    assert stored == {item: {STORED_AS[who] for who in sharepoint.holders(item)} for item in stored}


def forget_what_was_noted(checkpoints: FakeCheckpointStore) -> None:
    for key in [k for k in checkpoints.sync_points if OWED_RIGHTS_SYNC_POINT_KEY in k]:
        del checkpoints.sync_points[key]


@pytest.mark.parametrize("who", [BEN, MEMBERS, EVERYONE], ids=["a person", "a group", "everyone"])
@pytest.mark.parametrize(("part", "own_library"), [
    ("folder", False), ("folder-below", False), ("library", True), ("site", False), ("site", True),
], ids=["a folder", "a folder in a folder", "the library", "the site", "the site, over a library with its own rights"])
async def test_who_is_taken_off_a_part_loses_everything_below_it(connector, sharepoint, db, part, own_library, who) -> None:
    if own_library:
        sharepoint.rights["library"] = set(ALL)
        assert await sync(connector)

    sharepoint.take_off(who, part)
    sharepoint.api.requests.clear()
    assert await sync(connector)

    assert_as_in_sharepoint(db, sharepoint)
    assert STORED_AS[who] not in who_reads(db, "deep") | who_reads(db, "deep-inherits")
    assert all(sharepoint.is_in(part, item) for item in read_again(sharepoint)), "only what is below is read again"
    assert db.content_updates == [], "nothing is indexed again"

    sharepoint.changes = [[part]] if part in sharepoint.items else []
    sharepoint.api.requests.clear()
    assert await sync(connector)
    assert read_again(sharepoint) <= {part}, "read again once, not in every run"


@pytest.mark.parametrize(("part", "own_library"), [("folder", False), ("library", True), ("site", False)],
                         ids=["a folder", "the library", "the site"])
async def test_who_is_given_the_part_back_does_not_get_what_is_below_it_back(connector, sharepoint, db, part, own_library) -> None:
    if own_library:
        sharepoint.rights["library"] = set(ALL)
        assert await sync(connector)
    sharepoint.take_off(BEN, part)
    assert await sync(connector)

    sharepoint.rights[part].add(BEN)  # SharePoint gives back this part, and what takes its rights from it
    sharepoint.changes = [[part]] if part in sharepoint.items else []
    assert await sync(connector)

    assert BEN not in who_reads(db, "named") | who_reads(db, "deep") | who_reads(db, "deep-inherits")
    assert_as_in_sharepoint(db, sharepoint)


@pytest.mark.parametrize("part", ["folder-plain", "library"])
async def test_a_part_that_stops_inheriting_is_followed_too(connector, sharepoint, db, part) -> None:
    sharepoint.rights[part] = set(ALL)
    sharepoint.take_off(BEN, part)

    assert await sync(connector)

    assert BEN not in who_reads(db, "under-plain")
    assert_as_in_sharepoint(db, sharepoint)


async def test_a_reindex_that_writes_the_folder_first_does_not_hide_it(connector, sharepoint, db, checkpoints) -> None:
    sharepoint.rights["folder-plain"] = set(ALL)
    sharepoint.take_off(BEN, "folder-plain")
    renamed = sharepoint.drive_item("folder-plain") | {
        "name": "folder-renamed", "eTag": guid_etag(sharepoint.unique_id("folder-plain"), 2)}
    sharepoint.api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/folder-plain", renamed)

    await connector.reindex_records([db.records["folder-plain"]])
    remember_inheritance(db, checkpoints)

    assert db.records["folder-plain"].record_name == "folder-renamed"
    assert not db.inherit_edges["folder-plain"]
    assert await sync(connector)
    assert_as_in_sharepoint(db, sharepoint)


async def test_what_was_left_open_before_this_was_followed_is_closed_once(connector, sharepoint, db, checkpoints) -> None:
    """An earlier version wrote the folder and left what is below it; no change list names that again."""
    sharepoint.take_off(BEN, "folder")
    sharepoint.changes = []
    db.record_permissions["folder"] = [grant for grant in db.record_permissions["folder"] if grant.email != BEN]
    forget_what_was_noted(checkpoints)

    assert await sync(connector)

    assert_as_in_sharepoint(db, sharepoint)
    sharepoint.api.requests.clear()
    assert await sync(connector)
    assert read_again(sharepoint) == set()


async def test_only_what_could_not_be_read_is_read_by_the_next_run(connector, sharepoint, db) -> None:
    sharepoint.take_off(BEN, "folder")
    sharepoint.refused = {"named"}

    assert not await sync(connector), "the run says it could not read everything"

    assert BEN not in who_reads(db, "deep")
    sharepoint.refused = set()
    sharepoint.api.requests.clear()
    assert await sync(connector)
    assert_as_in_sharepoint(db, sharepoint)
    assert read_again(sharepoint) == {"named"}


async def test_a_full_sync_that_is_cut_off_still_owes_it(connector, sharepoint, db, checkpoints) -> None:
    sharepoint.take_off(BEN, "folder")
    sharepoint.refused = {"named"}
    assert not await sync(connector)
    # What a full sync's preparation does: only sync points stored with keepOnFullSync survive.
    for key in [k for k, v in checkpoints.sync_points.items() if not v.get("keepOnFullSync")]:
        del checkpoints.sync_points[key]
    sharepoint.refused = set()
    sharepoint.api.on("GET", delta_path(), graph_error(403, "accessDenied"))

    assert not await sync(connector)

    assert_as_in_sharepoint(db, sharepoint)


async def test_a_run_that_stops_after_the_folder_still_owes_what_is_below_it(connector, sharepoint, db) -> None:
    sharepoint.take_off(BEN, "folder")
    store = db.on_updated_record_permissions

    async def stops_at_the_file(record, permissions) -> None:
        if record.external_record_id == "named":
            raise RuntimeError("the store is away")
        await store(record, permissions)

    db.on_updated_record_permissions = stops_at_the_file
    assert not await sync(connector)
    assert BEN not in who_reads(db, "folder"), "the folder is stored as it is now"
    assert BEN in who_reads(db, "named")

    db.on_updated_record_permissions = store
    assert await sync(connector)

    assert_as_in_sharepoint(db, sharepoint)


@pytest.fixture
async def no_site_group(connector, sharepoint, db, checkpoints) -> None:
    """Two folders and what is in them are shared with no group of the site, whose members a reindex does not read."""
    for item in ("folder", "named", "folder-below", "deep", "under-plain", "folder-beside", "beside"):
        sharepoint.rights[item] = {ANA, BEN, EVERYONE}
    sharepoint.changes = [sharepoint.items]
    assert await sync(connector)
    assert_as_in_sharepoint(db, sharepoint)
    remember_inheritance(db, checkpoints)
    sharepoint.api.requests.clear()


async def reindex_renamed(connector, sharepoint, db, folder: str) -> None:
    """The folder has another name at the source, so the reindex writes it again, with the rights it has now."""
    item = sharepoint.drive_item(folder)
    sharepoint.api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/{folder}", item | {
        "name": f"{folder}-renamed", "eTag": guid_etag(sharepoint.unique_id(folder), 2),
        "parentReference": {**item["parentReference"], "siteId": SITE_ID}})
    await connector.reindex_records([db.records[folder]])


@pytest.mark.usefixtures("no_site_group")
async def test_what_a_sync_notes_while_a_reindex_is_at_it_is_read(connector, sharepoint, db, checkpoints) -> None:
    """The reindex has read what is owed, the sync notes all that Ben lost, and only then does the reindex write."""
    read, write, syncs = checkpoints.get_sync_point, checkpoints.update_sync_point_if, []
    noted, tried = asyncio.Event(), asyncio.Event()

    async def reads(key: str, **options: object) -> dict | None:
        stored = await read(key, **options)
        if OWED_RIGHTS_SYNC_POINT_KEY in key and not syncs:
            syncs.append(asyncio.create_task(sync(connector)))
            await asyncio.wait_for(noted.wait(), 10)
        return stored

    async def writes(key: str, *what: dict) -> bool:
        written = await write(key, *what)
        if noted.is_set():
            tried.set()
        else:  # by the sync, which goes on when the reindex has tried to write
            noted.set()
            await asyncio.wait_for(tried.wait(), 10)
        return written

    checkpoints.get_sync_point, checkpoints.update_sync_point_if = reads, writes
    sharepoint.take_off(BEN, "site")

    await reindex_renamed(connector, sharepoint, db, "folder-beside")
    await syncs[0]
    assert await sync(connector)

    assert_as_in_sharepoint(db, sharepoint)


CONFLICT = '{"error": true, "code": 409, "errorNum": 1200, "errorMessage": "write-write conflict"}'


@pytest.fixture
def first_note_refused(checkpoints, monkeypatch: pytest.MonkeyPatch) -> list[Exception]:
    """No note of the library is stored. The first one meets another's and is refused with the errors put here, as
    ArangoDB does; the wait before it is taken again is left out."""
    forget_what_was_noted(checkpoints)
    refusals, write = [], checkpoints.update_sync_point

    async def refuses(key: str, data: dict) -> None:
        if OWED_RIGHTS_SYNC_POINT_KEY in key and refusals:
            raise refusals.pop()
        await write(key, data)

    checkpoints.update_sync_point = refuses
    monkeypatch.setattr(graph_data_store, "_RETRY_BASE_DELAY", 0)
    return refusals


@pytest.mark.parametrize("part", ["folder", "site"])
async def test_a_first_note_that_meets_another_is_taken_in_the_same_sync(
    connector, sharepoint, db, first_note_refused, part,
) -> None:
    first_note_refused.extend(ArangoQueryError("Query failed", 409, CONFLICT) for _ in range(3))
    sharepoint.take_off(BEN, part)
    assert await sync(connector) and not first_note_refused
    assert_as_in_sharepoint(db, sharepoint)


@pytest.mark.usefixtures("no_site_group")
async def test_a_reindex_whose_first_note_meets_another_writes_the_folder(connector, sharepoint, db, first_note_refused) -> None:
    first_note_refused.append(ArangoQueryError("Query failed", 409, CONFLICT))
    sharepoint.take_off(BEN, "folder")
    await reindex_renamed(connector, sharepoint, db, "folder")
    assert not first_note_refused and BEN not in who_reads(db, "folder")
    assert await sync(connector)
    assert_as_in_sharepoint(db, sharepoint)


async def test_a_first_note_the_store_cannot_take_is_not_tried_again(connector, sharepoint, db, first_note_refused) -> None:
    """The run says that it is not complete, and the next one closes what is open."""
    first_note_refused.extend(RuntimeError("the store is away") for _ in range(2))
    sharepoint.take_off(BEN, "folder")
    assert not await sync(connector) and len(first_note_refused) == 1
    first_note_refused.clear()
    assert await sync(connector)
    assert_as_in_sharepoint(db, sharepoint)


@pytest.mark.parametrize("folder", ["folder-beside", "folder"], ids=["of another folder", "of the folder the sync has just read"])
@pytest.mark.usefixtures("no_site_group")
async def test_what_a_reindex_notes_while_a_sync_ends_is_read_by_the_next(connector, sharepoint, db, checkpoints, folder) -> None:
    read, late = checkpoints.get_sync_point, [folder]

    async def reads(key: str, **options: object) -> dict | None:
        stored = await read(key, **options)
        if OWED_RIGHTS_SYNC_POINT_KEY in key and late and sharepoint.reads_of("deep"):  # what is below the folder is read
            sharepoint.take_off(ANA, late[0])
            await reindex_renamed(connector, sharepoint, db, late.pop())
        return stored

    checkpoints.get_sync_point = reads
    sharepoint.take_off(BEN, "folder")

    await sync(connector)
    assert not late, "the reindex came in between"
    assert ANA not in who_reads(db, folder), "it wrote the folder: no later sync sees that change there"
    await sync(connector)

    assert_as_in_sharepoint(db, sharepoint)


async def test_more_folders_than_are_kept_one_by_one_owe_the_library(connector, sharepoint, db, monkeypatch) -> None:
    monkeypatch.setattr(sharepoint_online, "OWED_ITEMS_MAX", 1)
    sharepoint.take_off(BEN, "folder")
    sharepoint.take_off(BEN, "folder-beside")
    sharepoint.changes = [["folder"], ["folder-beside"]]

    assert await sync(connector)

    assert_as_in_sharepoint(db, sharepoint)


async def test_a_part_that_gives_nobody_less_costs_no_reads_below_it(connector, sharepoint, db) -> None:
    for part in ("site", "folder"):
        sharepoint.take_off(BEN, part)
    assert await sync(connector)
    for part in ("site", "folder"):
        sharepoint.rights[part].add(BEN)
    sharepoint.changes = [["folder", "inherits"]]
    sharepoint.api.requests.clear()

    assert await sync(connector)

    assert read_again(sharepoint) == {"folder"}
    assert_as_in_sharepoint(db, sharepoint)


@pytest.mark.parametrize("meanwhile", [
    None, "folder", "folder-below", "named",
], ids=["nothing changes", "a folder is renamed", "a folder in a folder is renamed", "a file is edited"])
async def test_a_blocked_account_that_is_opened_again_has_what_sharepoint_gives_it(
    connector, sharepoint, db, checkpoints, meanwhile,
) -> None:
    """Ben is named on the site and on what is below it. Blocking him takes none of these rights off him."""
    sharepoint.blocked = {BEN}
    assert await sync(connector)
    if meanwhile:
        sharepoint.changes = [[meanwhile]]
        assert await sync(connector)
        remember_inheritance(db, checkpoints)

    sharepoint.blocked = set()
    sharepoint.api.requests.clear()
    assert await sync(connector)

    assert_as_in_sharepoint(db, sharepoint)
    if not meanwhile:
        assert read_again(sharepoint) == set(), "nothing was lost, so nothing is read again"


@pytest.mark.parametrize("part", ["folder", "site"])
async def test_who_is_taken_off_while_blocked_does_not_get_what_is_below_back(connector, sharepoint, db, part) -> None:
    sharepoint.blocked = {BEN}
    assert await sync(connector)
    sharepoint.take_off(BEN, part)
    assert await sync(connector)

    sharepoint.blocked = set()
    assert await sync(connector)

    assert BEN not in who_reads(db, "named") | who_reads(db, "deep")
    assert_as_in_sharepoint(db, sharepoint)


async def test_a_grant_to_an_earlier_account_costs_no_reads_every_hour(connector, sharepoint, api, db, monkeypatch) -> None:
    """A file names an account that held Ben's address before him. It stays left out, though the address is that of an open account."""
    save = db.on_new_app_users

    async def on_new_app_users(users: list) -> None:  # as the processor: the accounts are admitted first
        await connector.source_accounts.before_link(users, lambda: save(users))

    monkeypatch.setattr(db, "on_new_app_users", on_new_app_users)
    api.on("GET", "/v1.0/directory/deletedItems/graph.user", page([]))
    api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/loose/permissions", page([
        {"id": "p1", "roles": ["read"], "grantedToV2": {"user": {"id": "an-earlier-ben", "displayName": "Ben", "email": BEN}}}]))
    sharepoint.changes = [["loose"]]
    assert await sync(connector)
    api.requests.clear()

    assert await sync(connector)

    assert read_again(sharepoint) == set()


async def test_a_deleted_sharing_link_costs_no_reads_elsewhere(connector, sharepoint, db) -> None:
    """The hidden group of a link holds Limited Access above what it opens, and goes with the link."""
    sharepoint.limited["site"] = {LINK}
    assert await sync(connector)
    sharepoint.limited["site"] = set()
    sharepoint.api.requests.clear()

    assert await sync(connector)

    assert read_again(sharepoint) == set()


async def test_who_only_passes_through_the_site_and_is_taken_off_it_loses_the_file(connector, sharepoint, db) -> None:
    """One file is shared with Ben, so SharePoint holds him on the site with Limited Access, which opens nothing."""
    sharepoint.take_off(BEN, "site")
    sharepoint.rights["loose"].add(BEN)
    sharepoint.limited["site"] = {BEN}
    sharepoint.changes = [["loose"]]
    assert await sync(connector)
    assert BEN in who_reads(db, "loose")

    sharepoint.limited["site"] = set()
    sharepoint.take_off(BEN, "site")
    assert await sync(connector)

    assert BEN not in who_reads(db, "loose")
    assert_as_in_sharepoint(db, sharepoint)


compared_only = pytest.mark.parametrize("sharepoint", [100], indirect=True, ids=["items compared"])


@compared_only
@pytest.mark.parametrize("part", ["folder", "library", "site"])
async def test_who_is_taken_off_and_put_back_between_two_syncs_loses_what_is_below(connector, sharepoint, db, part) -> None:
    """The part itself looks as before; SharePoint gives back that alone."""
    if part == "library":
        sharepoint.rights[part] = set(ALL)
        assert await sync(connector)
    sharepoint.take_off(BEN, part)
    sharepoint.rights[part].add(BEN)

    assert await sync(connector)

    assert BEN not in who_reads(db, "named") | who_reads(db, "deep")
    assert_as_in_sharepoint(db, sharepoint)


@compared_only
async def test_who_is_deleted_from_the_site_loses_a_file_nothing_else_named_them_on(connector, sharepoint, db) -> None:
    sharepoint.take_off(BEN, "site")
    sharepoint.rights["loose"].add(BEN)
    sharepoint.changes = [["loose"]]
    assert await sync(connector)
    assert BEN in who_reads(db, "loose")

    sharepoint.rights["loose"].discard(BEN)
    assert await sync(connector)

    assert_as_in_sharepoint(db, sharepoint)


@compared_only
async def test_an_item_that_is_no_longer_listed_opens_to_nobody_new(connector, sharepoint, db) -> None:
    """Whether it inherits again or is deleted, the change list tells; its folder's readers may never have read it."""
    sharepoint.rights["named"] = {ANA}
    sharepoint.changes = [["named"]]
    assert await sync(connector)

    sharepoint.rights.pop("named")
    assert await sync(connector)
    assert who_reads(db, "named") == {ANA}

    sharepoint.changes = [["named"]]
    assert await sync(connector)
    assert_as_in_sharepoint(db, sharepoint)


@compared_only
async def test_only_the_changed_items_are_read_and_a_named_one_once(connector, sharepoint, db) -> None:
    sharepoint.take_off(BEN, "folder-below")
    sharepoint.changes = [["deep", "folder-below"]]

    assert await sync(connector)

    assert {item: sharepoint.reads_of(item) for item in sharepoint.items if sharepoint.reads_of(item)} == {
        "folder-below": 1, "deep": 1}
    assert_as_in_sharepoint(db, sharepoint)


@compared_only
async def test_a_quiet_sync_asks_once_for_a_hundred_items_and_reads_none(connector, sharepoint, db) -> None:
    sharepoint.shared_below = {"folder"}  # Limited Access opens nothing

    assert await sync(connector)

    assert sharepoint.comparisons() == [len([item for item in sharepoint.items if item in sharepoint.rights])]
    assert not any(sharepoint.reads_of(item) for item in sharepoint.items)
    assert db.permission_updates == [] or {r.external_record_id for r, _ in db.permission_updates} == {PAGE_ID}


@compared_only
async def test_a_request_that_asks_too_much_is_halved(connector, sharepoint, db, monkeypatch) -> None:
    monkeypatch.setattr(sharepoint_online, "ASSIGNMENTS_PER_REQUEST", 4)
    sharepoint.longest_filter = 2
    sharepoint.take_off(BEN, "site")
    sharepoint.rights["site"].add(BEN)

    assert await sync(connector)

    own = len([item for item in sharepoint.items if item in sharepoint.rights])
    assert sharepoint.comparisons() == [4, *[2] * (own // 2), *[1] * (own % 2)], "the size that is answered serves for the rest"
    assert_as_in_sharepoint(db, sharepoint)


@compared_only
@pytest.mark.parametrize(("refusal", "longest", "asked"), [(500, 4, [4, 2]), (500, 100, [9]), (429, 4, [4] * 3), (503, 4, [4] * 3)],
                         ids=["refused", "refused, and few items", "throttled", "away"])
async def test_an_hour_in_which_the_role_assignments_are_not_told_costs_no_more(
    connector, sharepoint, monkeypatch, refusal, longest, asked,
) -> None:
    """Asked once more at half the size when that may help, and never item by item."""
    monkeypatch.setattr(sharepoint_online, "ASSIGNMENTS_PER_REQUEST", longest)
    sharepoint.longest_filter, sharepoint.refusal = 0, refusal

    assert await sync(connector)

    assert sharepoint.comparisons() == asked
    assert not any(sharepoint.reads_of(item) for item in sharepoint.items)


@compared_only
@pytest.mark.parametrize("part", ["site", "folder"])
async def test_what_is_not_answered_is_compared_by_the_parts_above_it(connector, sharepoint, db, part) -> None:
    sharepoint.not_answered = {"named"}
    sharepoint.take_off(BEN, part)

    assert await sync(connector)

    assert_as_in_sharepoint(db, sharepoint)


@compared_only
async def test_what_is_not_answered_is_not_taken_for_held_by_nobody(connector, sharepoint, db) -> None:
    sharepoint.not_answered = {"named"}
    assert await sync(connector)
    assert sharepoint.reads_of("named") == 0

    sharepoint.longest_filter = 0
    sharepoint.take_off(BEN, "site")
    sharepoint.rights["site"].add(BEN)
    assert await sync(connector), "a refused comparison does not fail the sync"
    assert BEN in who_reads(db, "named"), "nothing tells of the change yet"

    sharepoint.longest_filter, sharepoint.not_answered = 100, set()
    assert await sync(connector)
    assert_as_in_sharepoint(db, sharepoint)
