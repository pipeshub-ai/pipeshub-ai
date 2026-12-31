"""SharePoint Online: one part that cannot be read holds up nothing else, over the fake library of
``test_sharepoint_folder_filter_behaviour`` (Keep with keep.pdf; Excluded with x1.pdf and Sub, which holds y1.pdf; top.pdf) in
the site Eng, which has the page home, and beside it the site Ops with ops.pdf.

- What comes back from the trash and inherits its access needs what gives that access read in the same run: the site, the
  library, the people in the site's groups and the folders above it. Each library, and each site's pages, ask for themselves.
- What could not be read keeps what it had and does not pass for a success. A full sync notes it as kept and removes the rest
  that is gone.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
from collections import Counter
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
import test_sharepoint_online_sync_behaviour as online_sync
from aiolimiter import AsyncLimiter
from ms_graph_fakes import GRAPH, graph_error, json_response, page
from msgraph.generated.models.o_data_errors.o_data_error import ODataError
from sharepoint_behaviour_fakes import (
    DRIVE_ID,
    LIBRARY_REST,
    NO_DRAFTS,
    SITE_ID,
    SITE_URL,
    delta_path,
    delta_url,
    drive_path,
    drive_payload,
    ready_connector,
    rest_body,
    rest_results,
    role_assignment,
    root_item,
    route_sharepoint_http,
    serve_library_permissions,
    serve_site_pages_permissions,
    site_payload,
    sp_group,
    sp_user,
)
from test_sharepoint_folder_filter_behaviour import (
    GROUPS_DELTA,
    PAGES,
    SITE_REST,
    TREE,
    Library,
    file,
    folder,
    notices_delivered,
    read_of,
    run_reindex,
    sent,
    serve_site,
    set_filter,
    stored,
    token,
)
from test_sharepoint_online_sync_behaviour import (
    OPS_DRIVE,
    OPS_ID,
    OPS_REST,
    OPS_URL,
    RECORD_GROUPS,
    RECORDS,
    USER_GROUPS,
    ops_file,
    ops_root_item,
    run_full_sync,
    serve_group,
    site_page,
    user_member,
)
from test_sharepoint_reindex_sync_filters import JUNE_2024
from test_sharepoint_what_comes_back import gone

from app.config.constants.arangodb import AppStatus
from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.sync_runner import run_sync_task
from app.connectors.sources.microsoft.sharepoint_online.connector import (
    PERMISSION_MODEL_VERSION,
)
from app.connectors.sources.microsoft.sharepoint_online.sync_health import (
    SharePointSyncIncomplete,
)

if TYPE_CHECKING:
    import httpx

    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

ANA, BO = sp_user(11, "ana@contoso.com"), sp_user(12, "bo@contoso.com")
OPS_LIST_REST = f"{OPS_REST}/lists(guid'0b5c0000-0000-4000-8000-000000000002')"
# Items with permissions of their own: their number and id in SharePoint's list.
OWN = {item_id: (number, f"{number:08d}-0000-4000-8000-000000000000") for number, item_id in enumerate([*TREE, "k2"], 21)}
CLOSED = graph_error(423, "resourceLocked")
REFUSED = graph_error(403, "accessDenied")


class Eng(Library):
    """The fake library with a change list that names, as Graph's does, all that changed since the link it is asked with. A
    deleted folder takes what is in it along, and only the folder is named, also when it is restored."""

    def __init__(self, api: Any) -> None:  # noqa: ANN401
        super().__init__(api)
        self.items = copy.deepcopy(self.items)  # the tree is one for all test files
        self.hours: list[tuple[dict[str, Any], ...]] = []
        self.trash: dict[str, dict[str, Any]] = {}
        # How many items a page, and the first item of the page that is refused with all after it.
        self.per_page, self.refuse = 200, 1_000
        self.expired = self.stops = False  # the saved link is refused (410); the service stops where a page would be refused
        self.pages_a_run = 1_000  # after so many pages the next one is refused, until it is set again

    def changed(self, *items: dict[str, Any]) -> None:
        self.hours.append(items)
        held = Counter(item["parentReference"]["id"] for item in self.items.values())
        for item_id, item in self.items.items():
            if "folder" in item:
                item["folder"] = {"childCount": held[item_id]}

    def add(self, item: dict[str, Any]) -> None:
        self.items[item["id"]] = item
        self.changed(item)

    def delete(self, *item_ids: str) -> None:
        for item_id in item_ids:
            for under in [i for i in self.items if item_id in self.above(i)]:
                self.trash[under] = self.items.pop(under)
                self.serve(under, graph_error(404, "itemNotFound"))
        self.changed(*(gone(item_id) for item_id in item_ids))

    def restore(self, *item_ids: str) -> None:
        self.items |= self.trash
        for item_id, item in self.trash.items():
            self.serve(item_id, read_of(item, self.path_of(item["parentReference"]["id"])))
        self.trash = {}
        self.changed(*(self.items[item_id] for item_id in item_ids))

    def above(self, item_id: str) -> list[str]:
        found = []
        while item_id in self.items:
            found.append(item_id)
            item_id = self.items[item_id]["parentReference"]["id"]
        return found

    def _delta(self, request: httpx.Request) -> httpx.Response:
        since = self.api.query(request).get("token")
        if self.pages_a_run == 0:
            return REFUSED
        self.pages_a_run -= 1
        if since is None or since.startswith("page-"):  # the link at the end tells what changed since the first page
            began, start = (len(self.hours), 0) if since is None else map(int, since.split("-")[1:])
            if start >= self.refuse:
                return REFUSED
            items, end = [root_item(), *self.items.values()], start + self.per_page
            more = {"next_link": delta_url(f"page-{began}-{end}")} if end < len(items) else {"delta_link": delta_url(f"d{began}")}
            return json_response(page(items[start:end], **more))
        if self.expired:
            return graph_error(410, "resyncRequired")
        # Microsoft does not say whether a list of changes ends where it stood at its first page. Here it does, the worse case.
        hour, until, start = [*map(int, since[1:].split("-")), len(self.hours), 0][:3]
        if start >= self.refuse:
            if self.stops:
                raise asyncio.CancelledError
            return REFUSED
        items, end = [item for changes in self.hours[hour:until] for item in changes], start + self.per_page
        more = {"next_link": delta_url(f"d{hour}-{until}-{end}")} if end < len(items) else {"delta_link": delta_url(f"d{until}")}
        return json_response(page(items[start:end], **more))

    def asked(self) -> list[str | None]:
        """From where each listing of the library went on; None is its beginning."""
        return [self.api.query(r).get("token") for r in self.api.calls("GET", delta_path())]


def serve_ops(api: Any) -> None:  # noqa: ANN401
    ops = site_payload(OPS_ID, OPS_URL, "ops")
    api.on("GET", "/v1.0/sites", page([ops]))
    api.on("GET", f"/v1.0/sites/{OPS_ID}", ops)
    api.on("GET", f"/v1.0/sites/{OPS_ID}/sites", page([]))
    api.on("GET", f"{OPS_REST}/sitegroups", rest_results())
    api.on("GET", f"{OPS_REST}/roleassignments", rest_results())
    api.on("GET", drive_path(OPS_ID), page([drive_payload(OPS_DRIVE, "Ops Docs")]))
    api.on("GET", f"/v1.0/drives/{OPS_DRIVE}", {"id": OPS_DRIVE, "sharePointIds": {
        "listId": OPS_LIST_REST.rsplit("'", 2)[1], "siteUrl": OPS_URL}})
    api.on("GET", f"/v1.0/drives/{OPS_DRIVE}/root", ops_root_item())
    api.on("GET", OPS_LIST_REST, rest_body({"HasUniqueRoleAssignments": False, **NO_DRAFTS}))
    api.on("GET", f"{OPS_LIST_REST}/items", rest_results())
    list_ops(api, None, ops_root_item(), ops_file("o1", "ops.pdf"))
    api.on("GET", f"/v1.0/sites/{OPS_ID}/pages", page([]))


def list_ops(api: Any, link: str | None, *items: dict[str, Any], whole: bool = False) -> None:  # noqa: ANN401
    """What the library of Ops names after ``link``, with ``whole`` from its beginning too, and nothing after any other."""
    def listed(request: httpx.Request) -> httpx.Response:
        named = items if api.query(request).get("token") in (link, None if whole else link) else ()
        return json_response(page(list(named), delta_link=delta_url("o-next" if link else "o1", OPS_DRIVE)))

    api.on("GET", delta_path(OPS_DRIVE, OPS_ID), listed)
    api.on("GET", delta_path(OPS_DRIVE), listed)


def close_ops(api: Any, answer: Any = CLOSED) -> None:  # noqa: ANN401
    """Every call about the site is refused, as Microsoft does for an archived one."""
    for path in (f"/v1.0/sites/{OPS_ID}/sites", drive_path(OPS_ID), f"/v1.0/sites/{OPS_ID}/pages", f"/v1.0/drives/{OPS_DRIVE}/root",
                 f"/v1.0/drives/{OPS_DRIVE}", delta_path(OPS_DRIVE), f"{OPS_REST}/roleassignments", f"{OPS_REST}/sitegroups"):
        api.on("GET", path, answer)


def serve_third(api: Any, site_id: str, url: str, answer: Any = None) -> dict[str, Any]:  # noqa: ANN401
    """A third site with one page, Past; with ``answer`` every call about it gets that. Its entry for a list of sites."""
    path = url.removeprefix("https://contoso.sharepoint.com")
    payload = site_payload(site_id, url, url.rsplit("/", 1)[-1])
    served = {f"/v1.0/sites/{site_id}": payload, f"/v1.0/sites/{site_id}/sites": page([]), drive_path(site_id): page([]),
              f"/v1.0/sites/{site_id}/pages": page([{**site_page("past", "Past"), "webUrl": f"{url}/SitePages/past.aspx"}]),
              f"{path}/_api/web/sitegroups": rest_results(), f"{path}/_api/web/roleassignments": rest_results(),
              f"{path}/_api/web/GetList('{path}/SitePages')": rest_body({"HasUniqueRoleAssignments": False, **NO_DRAFTS}),
              f"{path}/_api/web/GetList('{path}/SitePages')/items": rest_results(
                  {"Id": 3, "UniqueId": "past", "HasUniqueRoleAssignments": False, "FileRef": f"{path}/SitePages/past.aspx"})}
    for route, body in served.items():
        api.on("GET", route, answer or body)
    return payload


def own_access(api: Any, library: Eng, *item_ids: str, readers: tuple[dict[str, Any], ...] = (ANA,)) -> None:  # noqa: ANN401
    """These items, and no others, have permissions of their own."""
    for item_id in item_ids:
        library.items[item_id] = item = {**library.items[item_id], "sharepointIds": {"listItemUniqueId": OWN[item_id][1]}}
        library.serve(item_id, read_of(item, library.path_of(item["parentReference"]["id"])))
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/{item_id}/permissions", page([]))
        api.on("GET", roles_on(item_id), rest_results(*(role_assignment(who, "Read") for who in readers)))
    serve_library_permissions(api, unique_items=tuple(OWN[item_id] for item_id in item_ids))


def roles_on(item_id: str) -> str:
    return f"{LIBRARY_REST}/items({OWN[item_id][0]})/roleassignments"


def readers_of(db: Any, item_id: str) -> set[str]:  # noqa: ANN401
    return {grant.email for grant in db.record_permissions[item_id]}


async def run(connector: SharePointConnector) -> str:
    """One hourly run by the platform's own runner, and how it recorded the end of it."""
    graph = AsyncMock()
    graph.get_document.return_value = {"id": connector.connector_id, "status": AppStatus.SYNCING.value}
    with contextlib.suppress(SharePointSyncIncomplete, ODataError):
        await run_sync_task(connector, connector.connector_id, graph, logging.getLogger("test.one_part"),
                            start_status=AppStatus.SYNCING.value)
    await notices_delivered(connector)
    ended = [c.args[2] for c in graph.update_node.await_args_list if c.args[2].get("status") == AppStatus.IDLE.value]
    return ended[-1][ConnectorStateKeys.LAST_SYNC_OUTCOME]


@pytest.fixture(autouse=True)
def at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The connector's own requests a second, and the backoff of repeated notices, are not what these tests are about."""
    async def goes_on(*_: object) -> None:
        return None

    monkeypatch.setattr("app.sources.client.resilience.ResiliencePolicy.acquire", goes_on)
    monkeypatch.setattr(AsyncLimiter, "acquire", goes_on)
    monkeypatch.setattr(BaseConnector, "_notification_cache", {})
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())


@pytest.fixture
def api(cloud: Any, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    route_sharepoint_http(monkeypatch, cloud)
    serve_site(cloud)
    serve_ops(cloud)
    cloud.on("GET", PAGES, page([site_page("home", "Home")]))
    return cloud


@pytest.fixture
def library(api: Any) -> Eng:  # noqa: ANN401
    return Eng(api)


@pytest.fixture
async def synced(api: Any, library: Eng, db: Any, checkpoints: Any) -> SharePointConnector:  # noqa: ANN401
    """Both sites were read once; what is deleted from now on goes to the trash."""
    db.keep_trash()
    connector = await ready_connector(api, db, checkpoints)
    assert await run(connector) == "succeeded"
    assert {*TREE, "home", "o1"} <= stored(db)
    return connector


class TestAWholeSite:
    @pytest.mark.parametrize(("ops", "ends"), [(close_ops, "partial"), (lambda _: None, "succeeded")], ids=["closed", "open"])
    async def test_in_the_other_what_was_deleted_comes_back(self, synced, api, library, db, checkpoints, ops, ends) -> None:
        ops(api)
        library.delete("k", "t1")
        api.on("GET", PAGES, page([]))
        assert await run(synced) == ends
        assert not {"k", "k1", "t1", "home"} & stored(db)

        library.restore("k", "t1")
        api.on("GET", PAGES, page([site_page("home", "Home")]))
        assert await run(synced) == ends

        assert {"k", "k1", "t1", "home"} <= stored(db)
        assert token(checkpoints) == "d2"
        assert "o1" in stored(db), "and what the closed one holds stays"
        assert await run(synced) == ends
        assert library.asked() == [None, "d0", "d1", "d2"], "no hour lists the library from its beginning"

    async def test_the_notice_and_the_card_name_it(self, synced, api) -> None:
        close_ops(api)

        await run(synced)
        await run(synced)

        (notice,) = sent(synced, "could not read everything")  # the platform's backoff keeps back the same words
        assert f"Ops ({OPS_URL})" in notice["message"] and OPS_ID not in notice["message"]
        assert "left as they were" in notice["message"]
        assert f"pages of site Ops ({OPS_URL}): listing failed" in synced.last_sync_summary["skipped"], "the card's words"

    @pytest.mark.parametrize(("answer", "stays"), [(graph_error(404, "itemNotFound"), False), (CLOSED, True)], ids=["gone", "closed too"])
    async def test_a_third_one_goes_when_microsoft_says_it_is_gone(self, synced, api, db, answer, stays) -> None:
        old, url = OPS_ID.replace("3", "5"), OPS_URL.replace("ops", "old")
        api.on("GET", "/v1.0/sites", page([site_payload(OPS_ID, OPS_URL, "ops"), serve_third(api, old, url)]))
        assert await run(synced) == "succeeded" and "past" in stored(db)

        close_ops(api)
        api.on("GET", "/v1.0/sites", page([site_payload(OPS_ID, OPS_URL, "ops")]))
        api.on("GET", f"/v1.0/sites/{old}", answer)

        assert await run(synced) == "partial"
        assert (old in db.record_groups) is ("past" in stored(db)) is stays
        serve_ops(api)
        assert await run(synced) == ("partial" if stays else "succeeded"), "the one that is not listed counts by itself"

    async def test_a_listing_cut_short_is_no_success_and_removes_nothing(self, synced, api, library, db, checkpoints) -> None:
        """A page without a next link and without a delta link is not the last one."""
        held, api_delta = stored(db), library._delta
        api.on("GET", delta_path(), page([root_item(), library.items["k"]]))
        await run_full_sync(synced, db, checkpoints)
        assert synced.full_sync_coverage().read_failed and stored(db) == held
        assert await run(synced) == "partial"

        library.items["late"] = file("late", "late.pdf", "k")
        api.on("GET", delta_path(), api_delta)
        assert await run(synced) == "succeeded" and "late" in stored(db), "it is listed again, not taken for read"

    async def test_subsites_that_cannot_be_listed_are_no_success(self, synced, api, library, db) -> None:
        api.on("GET", f"/v1.0/sites/{OPS_ID}/sites", CLOSED)
        library.delete("t1")
        assert await run(synced) == "partial"
        library.restore("t1")

        assert await run(synced) == "partial" and "t1" in stored(db)

    async def test_a_folder_filter_is_applied_and_taken_back(self, synced, api, library, db, checkpoints) -> None:
        """Each change of it has the platform read everything again."""
        close_ops(api)
        set_filter(synced, f"{DRIVE_ID}:x")
        await run_full_sync(synced, db, checkpoints)
        assert stored(db) & set(TREE) == {"k", "k1", "t1"}

        set_filter(synced)
        await run_full_sync(synced, db, checkpoints)
        assert stored(db) & set(TREE) == set(TREE)

    async def test_a_site_filter_that_names_it_is_applied(self, synced, api, db, checkpoints) -> None:
        """Microsoft neither lists it nor calls it gone. It is known, so the entry names a site and nothing is guessed."""
        close_ops(api)
        api.on("GET", "/v1.0/sites", page([]))
        api.on("GET", f"/v1.0/sites/{OPS_ID}", CLOSED)
        set_filter(synced, site_ids={"operator": "in", "type": "multiselect", "value": [OPS_ID]})

        await run_full_sync(synced, db, checkpoints)

        assert stored(db) == {f"{OPS_DRIVE}:root:root-ops", "o1"}
        assert sent(synced, "site filter") == []

    @pytest.mark.parametrize("listed", [True, False], ids=["listed", "not listed any more"])
    @pytest.mark.parametrize(("answer", "left_out", "ends"), [
        (CLOSED, True, "succeeded"), (CLOSED, False, "partial"), (graph_error(503, "serviceNotAvailable"), True, "partial"),
    ], ids=["archived and left out", "archived", "left out, and without an answer"])
    async def test_left_out_by_the_filter_it_is_told_only_while_microsoft_does_not_say_that_it_is_locked(
        self, synced, api, db, checkpoints, listed, answer, left_out, ends,
    ) -> None:
        """It answers 423 to every call then, and only an admin ends that. Without an answer it may have a new subsite."""
        close_ops(api, answer)
        api.on("GET", f"/v1.0/sites/{OPS_ID}", answer)
        if not listed:
            api.on("GET", "/v1.0/sites", page([]))
        if left_out:
            set_filter(synced, site_ids={"operator": "not_in", "type": "multiselect", "value": [OPS_ID]})

        gone = await run_full_sync(synced, db, checkpoints)

        assert (f"{RECORDS}/o1" in gone or "o1" not in stored(db)) is left_out
        assert synced.full_sync_coverage().read_failed is (ends == "partial")
        assert await run(synced) == ends

    @pytest.mark.parametrize("removed", [False, True], ids=["", "removed by the filter before that"])
    async def test_a_held_filter_removes_nothing_so_it_is_told_while_it_can_be_opened(self, synced, api, db, checkpoints, removed) -> None:
        """An entry of the filter names no site, until the last two runs: then it applies, and nobody starts a full sync."""
        labs, only = OPS_ID.replace("3", "6"), {"operator": "in", "type": "multiselect"}
        if removed:
            set_filter(synced, site_ids={**only, "value": [SITE_ID]})
            await run_full_sync(synced, db, checkpoints)
        set_filter(synced, site_ids={**only, "value": [SITE_ID, labs]})
        await run_full_sync(synced, db, checkpoints)
        assert await run(synced) == "succeeded", "while it can be read, nothing is missing"
        close_ops(api)
        api.on("GET", f"/v1.0/sites/{OPS_ID}", CLOSED)
        api.on("GET", "/v1.0/sites", page([]))
        await run_full_sync(synced, db, checkpoints)

        assert await run(synced) == ("succeeded" if removed else "partial")
        assert ("o1" in stored(db)) is any(OPS_ID in problem for problem in synced._health.problems) is not removed

        api.on("GET", "/v1.0/sites", page([serve_third(api, labs, OPS_URL.replace("ops", "labs"))]))
        assert [await run(synced), await run(synced)] == ["succeeded"] * 2
        assert "past" in stored(db) and "o1" not in stored(db)

    @pytest.mark.parametrize("answer", [CLOSED, graph_error(503, "serviceNotAvailable")], ids=["archived", "without an answer"])
    async def test_a_subsite_of_one_that_is_left_out_stays_and_is_told_until_it_is_left_out_too(self, synced, api, db, checkpoints, answer) -> None:
        labs, url = OPS_ID.replace("3", "6"), f"{OPS_URL}/labs"
        api.on("GET", f"/v1.0/sites/{OPS_ID}/sites", page([serve_third(api, labs, url)]))
        assert await run(synced) == "succeeded" and "past" in stored(db)
        close_ops(api, answer)
        api.on("GET", f"/v1.0/sites/{OPS_ID}", answer)
        serve_third(api, labs, url, answer)
        set_filter(synced, site_ids={"operator": "not_in", "type": "multiselect", "value": [OPS_ID]})

        gone = await run_full_sync(synced, db, checkpoints)
        assert f"{RECORDS}/past" not in gone and {"past"} <= stored(db)
        assert await run(synced) == "partial" and any(labs in problem for problem in synced._health.problems)

        set_filter(synced, site_ids={"operator": "not_in", "type": "multiselect", "value": [OPS_ID, labs]})
        assert f"{RECORDS}/past" in await run_full_sync(synced, db, checkpoints)
        assert await run(synced) == ("succeeded" if answer is CLOSED else "partial")

    async def test_a_created_by_filter_lists_a_library_once(self, synced, api, library, db) -> None:
        """Not every hour, for as long as the other site is closed."""
        close_ops(api)
        library.items["t1"]["createdBy"] = {"user": {"id": "u2", "email": "bo@contoso.com"}}
        api.on("GET", "/v1.0/users", page([{"id": f"u{n}", "displayName": who, "mail": f"{who}@contoso.com", "accountEnabled": True}
                                            for n, who in enumerate(("ana", "bo"), 1)], count=2))
        set_filter(synced, created_by={"operator": "not_in", "type": "list", "value": ["bo@contoso.com"]})
        assert [await run(synced) for _ in range(3)] == ["partial"] * 3
        assert "t1" not in stored(db) and "k1" in stored(db)

        set_filter(synced)
        assert [await run(synced) for _ in range(3)] == ["partial"] * 3

        assert "t1" in stored(db)
        assert library.asked() == [None, None, "d0", "d0", None, "d0", "d0"]


def serve_second(api: Any, **s1: Any) -> str:  # noqa: ANN401
    """A second library in Eng, listed after the first, with s1.pdf, which every list of changes names. Its id."""
    second, root = "b!second", {**root_item(), "id": "root-second", "parentReference": {"driveId": "b!second"}}
    filed = {**file("s1", "s1.pdf", "root-second"), **s1}
    filed["parentReference"]["driveId"] = second
    api.on("GET", drive_path(), page([drive_payload(), drive_payload(second, "Second")]))
    api.on("GET", f"/v1.0/drives/{second}/root", root)
    api.on("GET", delta_path(second), page([root, filed], delta_link=delta_url("s", second)))
    serve_library_permissions(api, drive_id=second)
    return second


async def test_a_file_that_cannot_be_read_leaves_nobody_on_the_next_library_and_the_pages(synced, api, library, db, checkpoints) -> None:
    """Its library is listed in full in that hour, and what is noted there for the file has to be a value that each store takes:
    refused, the note ends the site's run, and Bo stays on all that comes after it."""
    own_access(api, library, "t1", readers=(ANA, BO))
    number, unique_id = 51, "00000051-0000-4000-8000-000000000000"
    second = serve_second(api, sharepointIds={"listItemUniqueId": unique_id})
    api.on("GET", f"/v1.0/drives/{second}/items/s1/permissions", page([]))
    serve_library_permissions(api, unique_items=(OWN["t1"], (number, unique_id)))

    def shared_with(*people: dict[str, Any]) -> None:
        roles = tuple(role_assignment(who, "Read") for who in people)
        api.on("GET", f"{LIBRARY_REST}/items({number})/roleassignments", rest_results(*roles))
        serve_site_pages_permissions(api, ((3, "home"),), {3: roles})

    shared_with(ANA, BO)
    library.changed(library.items["t1"])
    assert await run(synced) == "succeeded"
    both = {"ana@contoso.com", "bo@contoso.com"}
    assert [readers_of(db, item_id) for item_id in ("t1", "s1", "home")] == [both] * 3
    link = checkpoints.values_for(f"{SITE_ID}/{DRIVE_ID}")
    link["readWith"], began = None, link["deltaLink"]  # as before an update that lists each library in full once

    shared_with(ANA)
    api.on("GET", roles_on("t1"), REFUSED)
    library.changed(library.items["t1"])
    assert await run(synced) == "partial"

    assert [readers_of(db, item_id) for item_id in ("t1", "s1", "home")] == [both, {"ana@contoso.com"}, {"ana@contoso.com"}]
    assert link["owed"][0] == 1 and link["deltaLink"] == began


async def test_one_library_holds_up_neither_the_other_nor_the_pages(synced, api, library, db) -> None:
    second = serve_second(api)
    assert await run(synced) == "succeeded" and "s1" in stored(db)

    for path in (f"/v1.0/drives/{second}", f"/v1.0/drives/{second}/root", delta_path(second)):
        api.on("GET", path, REFUSED)
    library.delete("k")
    api.on("GET", PAGES, page([]))
    assert await run(synced) == "partial" and not {"k", "k1", "home"} & stored(db)
    library.restore("k")
    api.on("GET", PAGES, page([site_page("home", "Home")]))

    assert await run(synced) == "partial"

    assert {"k", "k1", "home", "s1"} <= stored(db)


async def test_a_removal_that_breaks_off_holds_up_nothing_else(synced, api, library, db, monkeypatch) -> None:
    """It is our own store that did not finish, and what nobody may open any longer is still there: the run fails."""
    library.delete("t1")
    assert await run(synced) == "succeeded"
    library.restore("t1")
    api.on("GET", drive_path(OPS_ID), page([]))
    api.on("GET", f"/v1.0/drives/{OPS_DRIVE}", graph_error(404, "itemNotFound"))
    remove = db.on_record_group_deleted
    monkeypatch.setattr(db, "on_record_group_deleted", AsyncMock(return_value=False))

    assert await run(synced) == "failed" and {"t1", "o1"} <= stored(db)
    (notice,) = sent(synced, "could not read everything")
    assert f"removal of library Ops Docs ({SITE_URL}/Ops Docs)" in notice["message"]

    monkeypatch.setattr(db, "on_record_group_deleted", remove)
    assert await run(synced) == "succeeded" and "o1" not in stored(db)


class TestWhoMayOpenAPart:
    """Bo is taken off in the very hour in which a file and a page come back, and what says so cannot be read."""

    GATES = {"the site's permissions": f"{SITE_REST}/roleassignments", "its groups": f"{SITE_REST}/sitegroups",
             "the people in a group": f"{SITE_REST}/sitegroups/GetById(5)/users",
             "the library's permissions": f"{LIBRARY_REST}/roleassignments", "whether the library has its own": LIBRARY_REST}

    @staticmethod
    def members(api: Any, *people: dict[str, Any]) -> None:  # noqa: ANN401
        api.on("GET", f"{SITE_REST}/sitegroups", rest_results(sp_group(5, "Eng Members")))
        api.on("GET", f"{SITE_REST}/sitegroups/GetById(5)/users", rest_results(*people))
        api.on("GET", f"{SITE_REST}/roleassignments", rest_results(role_assignment(sp_group(5, "Eng Members"), "Read")))

    @pytest.fixture
    async def returning(self, synced: SharePointConnector, api: Any, library: Eng, db: Any) -> SharePointConnector:  # noqa: ANN401
        self.members(api, ANA, BO)
        serve_library_permissions(api, unique=True, role_assignments=(role_assignment(sp_group(5, "Eng Members"), "Read"),))
        library.delete("t1")
        api.on("GET", PAGES, page([]))
        list_ops(api, "o1", gone("o1"))
        assert await run(synced) == "succeeded"
        assert not {"t1", "home", "o1"} & stored(db)
        assert db.user_groups[f"{SITE_ID}-5"] == ["ana@contoso.com", "bo@contoso.com"]
        self.members(api, ANA)
        library.restore("t1")
        api.on("GET", PAGES, page([site_page("home", "Home")]))
        list_ops(api, "o-next", ops_file("o1", "ops.pdf"))
        return synced

    @pytest.mark.parametrize("gate", GATES)
    async def test_there_they_wait_and_elsewhere_they_do_not(self, returning, api, library, db, checkpoints, gate) -> None:
        answered = next(answer for _, path, answer in api._routes if path == self.GATES[gate])
        api.on("GET", self.GATES[gate], REFUSED)

        for _ in range(3):
            assert await run(returning) == "partial"
            assert "t1" not in stored(db) and "o1" in stored(db)
            assert ("home" in stored(db)) is ("library" in gate), "a page takes the access of its site"
            assert token(checkpoints) == "d1", "the next run finds it again"

        api.on("GET", self.GATES[gate], answered)
        assert await run(returning) == "succeeded"
        assert {"t1", "home"} <= stored(db) and db.user_groups[f"{SITE_ID}-5"] == ["ana@contoso.com"]
        assert token(checkpoints) == "d2" and None not in library.asked()[1:]

    @pytest.mark.parametrize("gate", ["its groups", "the people in a group"])
    async def test_so_does_what_lies_in_a_folder_that_alone_names_the_group(self, synced, api, library, db, gate) -> None:
        """Neither the site nor the library names it, and no change names Keep: that the group is unread is all that says so."""
        self.members(api, ANA, BO)
        own_access(api, library, "k", readers=(sp_group(5, "Eng Members"),))
        api.on("GET", f"{SITE_REST}/roleassignments", rest_results(role_assignment(ANA, "Read")))
        library.changed(library.items["k"])
        library.delete("k1")
        assert await run(synced) == "succeeded" and "k1" not in stored(db)
        assert db.user_groups[f"{SITE_ID}-5"] == ["ana@contoso.com", "bo@contoso.com"]
        library.restore("k1")
        self.members(api, ANA)
        api.on("GET", f"{SITE_REST}/roleassignments", rest_results(role_assignment(ANA, "Read")))
        answered = next(answer for _, path, answer in api._routes if path == self.GATES[gate])
        api.on("GET", self.GATES[gate], REFUSED)
        assert await run(synced) == "partial" and "k1" not in stored(db), "Bo is still in the group"

        api.on("GET", self.GATES[gate], answered)
        assert await run(synced) == "succeeded"
        assert "k1" in stored(db) and db.user_groups[f"{SITE_ID}-5"] == ["ana@contoso.com"]

    async def test_an_edit_there_does_not_wait(self, returning, api, library, db) -> None:
        """What is stored keeps the access it has, and gets its new name."""
        api.on("GET", f"{SITE_REST}/roleassignments", REFUSED)
        library.items["k1"] = renamed = {**library.items["k1"], "eTag": "e2", "name": "renamed.pdf"}
        library.changed(renamed)
        api.on("GET", PAGES, page([site_page("home", "Home"), site_page("news", "News")]))

        assert await run(returning) == "partial"

        assert db.records["k1"].record_name == "renamed.pdf"
        assert "news" in stored(db) and "home" not in stored(db), "a page that was never there does not come back"

    async def test_with_all_of_it_read_they_come_back_at_once(self, returning, db) -> None:
        assert await run(returning) == "succeeded"
        assert {"t1", "home", "o1"} <= stored(db) and db.user_groups[f"{SITE_ID}-5"] == ["ana@contoso.com"]


class TestAnEntraGroupThatIsRefused:
    """Whom it lets in is not known, so what comes back waits, three runs at most: then nobody is in it any more."""

    GROUP = "32537252-0676-4c47-a372-2d9356345611"
    CLAIM = {"LoginName": f"c:0t.c|tenant|{GROUP}", "Title": "Staff", "PrincipalType": 4}

    @classmethod
    def served(cls, api: Any) -> None:  # noqa: ANN401
        staff = {"id": cls.GROUP, "displayName": "Staff"}
        api.on("GET", GROUPS_DELTA, page([staff], delta_link=f"{GRAPH}/groups/delta?$deltatoken=D2"))
        api.on("GET", "/v1.0/groups", page([staff]))
        api.on("GET", f"/v1.0/groups/{cls.GROUP}", staff)
        serve_group(api, cls.GROUP, [user_member("u1", "ana@contoso.com"), user_member("u2", "bo@contoso.com")])

    @classmethod
    def refused(cls, api: Any) -> None:  # noqa: ANN401
        api.on("GET", f"/v1.0/groups/{cls.GROUP}/transitiveMembers", REFUSED)

    @pytest.fixture
    async def returning(self, synced: SharePointConnector, api: Any, library: Eng, db: Any) -> SharePointConnector:  # noqa: ANN401
        self.served(api)
        library.delete("t1")
        assert await run(synced) == "succeeded" and len(db.user_groups[self.GROUP]) == 2
        library.restore("t1")
        self.refused(api)
        return synced

    @pytest.mark.parametrize("named", ["in the list of changes", "in the list of all groups"])
    async def test_it_may_let_somebody_in_anywhere_so_all_waits(self, returning, checkpoints, db, named) -> None:
        if named == "in the list of all groups":  # the place in the list of changes is not saved while one is unread
            checkpoints.values_for("organization/org-1").update(deltaLink=None, nextLink=None)

        ends = [(await run(returning), "t1" in stored(db), len(db.user_groups[self.GROUP])) for _ in range(4)]

        assert ends == [("failed", False, 2), ("failed", False, 2), ("partial", True, 0), ("partial", True, 0)]

    async def test_once_closed_it_is_asked_for_in_every_run_and_nothing_waits_for_it(self, returning, api, library, db) -> None:
        """No change names it any more."""
        assert [await run(returning) for _ in range(3)] == ["failed", "failed", "partial"] and db.user_groups[self.GROUP] == []
        nothing_new = page([], delta_link=f"{GRAPH}/groups/delta?$deltatoken=D3")
        api.on("GET", GROUPS_DELTA, nothing_new)
        library.delete("k1")
        assert await run(returning) == "partial" and "k1" not in stored(db)
        library.restore("k1")
        assert await run(returning) == "partial" and "k1" in stored(db) and db.user_groups[self.GROUP] == []

        self.served(api)
        api.on("GET", GROUPS_DELTA, nothing_new)
        assert await run(returning) == "succeeded" and len(db.user_groups[self.GROUP]) == 2

    async def test_in_a_group_of_a_site_it_concerns_that_site(self, returning, api, db) -> None:
        api.on("GET", GROUPS_DELTA, page([], delta_link=f"{GRAPH}/groups/delta?$deltatoken=D3"))
        TestWhoMayOpenAPart.members(api, ANA, self.CLAIM)

        ends = [(await run(returning), "t1" in stored(db)) for _ in range(4)]

        assert ends == [("partial", False), ("partial", False), ("partial", True), ("partial", True)]
        assert db.user_groups[f"{SITE_ID}-5"] == ["ana@contoso.com"]


@pytest.mark.parametrize("own", [False, True], ids=["inherits", "permissions of its own"])
@pytest.mark.parametrize("filtered", [False, True], ids=["no filter", "filter"])
class TestAFileThatCanNeverBeRead:
    """Keep holds keep.pdf, which has permissions of its own, and second.pdf. It is deleted and restored."""

    @pytest.fixture
    async def deleted(self, synced: SharePointConnector, api: Any, library: Eng, db: Any, filtered: bool, own: bool) -> SharePointConnector:  # noqa: ANN401
        library.add(file("k2", "second.pdf", "k"))
        own_access(api, library, "k1", *(["k"] if own else []))
        if filtered:
            set_filter(synced, f"{DRIVE_ID}:x")
        assert await run(synced) == "succeeded" and {"k", "k1", "k2"} <= stored(db)
        library.delete("k")
        assert await run(synced) == "succeeded" and not {"k", "k1", "k2"} & stored(db)
        library.restore("k")
        return synced

    async def test_the_folder_comes_back_without_it(self, deleted, api, library, db, checkpoints) -> None:
        api.on("GET", roles_on("k1"), REFUSED)
        link = token(checkpoints)
        assert await run(deleted) == "partial"
        assert {"k", "k2"} <= stored(db) and "k1" not in stored(db)

        library.add(file("k3", "added.pdf", "k"))
        assert await run(deleted) == "partial"
        assert {"k", "k2", "k3"} <= stored(db) and "k1" not in stored(db)
        assert db.records["k"].external_revision_id is None and library.listings("k") == 2, "so each run looks into it again"
        assert token(checkpoints) == link

        api.on("GET", roles_on("k1"), rest_results(role_assignment(ANA, "Read")))
        assert await run(deleted) == "succeeded"
        assert {"k", "k1", "k2", "k3"} <= stored(db) and readers_of(db, "k1") == {"ana@contoso.com"}
        assert db.records["k"].external_revision_id == "e-k" and token(checkpoints) != link
        assert await run(deleted) == "succeeded" and library.listings("k") == 3, "and then no more"

    async def test_with_all_of_it_read_nothing_is_missing(self, deleted, library, db) -> None:
        assert await run(deleted) == "succeeded"
        assert {"k", "k1", "k2"} <= stored(db) and library.listings("k") == 1


class TestAFolderThatCanNeverBeRead:
    @staticmethod
    def fails_for(connector: SharePointConnector, item_id: str, patch: pytest.MonkeyPatch) -> None:
        """Our own code breaks off at this item, before its access is known."""
        access = connector._drive_item_access

        async def broken(item: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if item.id == item_id:
                raise ValueError(item_id)
            return await access(item, *args, **kwargs)

        patch.setattr(connector, "_drive_item_access", broken)

    @pytest.mark.parametrize(("in_it", "named"), [(True, False), (True, True), (False, False)],
                             ids=["what is in it", "what is in it and named itself", "a file in it"])
    async def test_one_our_own_code_fails_on_counts_as_unread(self, synced, api, library, db, in_it, named) -> None:
        """Bo may no longer open the folder, and it still names Bo. The change list names Keep, and Excluded with Sub in it, which
        only the listing of Excluded meets; or y1.pdf in Sub as well."""
        folder, back = ("y", "x") if in_it else ("k", "k1")
        own_access(api, library, folder, readers=(ANA, BO))
        library.changed(library.items[folder])
        assert await run(synced) == "succeeded" and readers_of(db, folder) == {"ana@contoso.com", "bo@contoso.com"}
        library.delete(back, "t1")
        assert await run(synced) == "succeeded" and not {back, "t1"} & stored(db)
        api.on("GET", roles_on(folder), rest_results(role_assignment(ANA, "Read")))
        library.restore(back, "t1")
        if not in_it or named:
            library.changed(library.items["y1" if named else folder])
        with pytest.MonkeyPatch.context() as patched:
            self.fails_for(synced, folder, patched)
            assert await run(synced) == "failed"
        assert {"t1", *(("x", "x1") if in_it else ())} <= stored(db), "what is not in it does not wait"
        assert not {"y1" if in_it else "k1"} & stored(db)

        assert await run(synced) == "succeeded"
        assert {"y", "y1", "k", "k1", "t1"} <= stored(db) and readers_of(db, folder) == {"ana@contoso.com"}

    async def test_what_is_around_it_comes_back_and_it_waits_with_what_is_in_it(self, synced, api, library, db) -> None:
        """Sub has permissions of its own; Excluded, in which it lies, is deleted and restored."""
        own_access(api, library, "y")
        library.changed(library.items["y"])
        assert await run(synced) == "succeeded" and readers_of(db, "y") == {"ana@contoso.com"}
        library.delete("x")
        assert await run(synced) == "succeeded" and not {"x", "x1", "y", "y1"} & stored(db)
        library.restore("x")
        api.on("GET", roles_on("y"), REFUSED)

        for _ in range(2):
            assert await run(synced) == "partial"
            assert {"x", "x1"} <= stored(db) and not {"y", "y1"} & stored(db)

        api.on("GET", roles_on("y"), rest_results(role_assignment(ANA, "Read")))
        assert await run(synced) == "succeeded"
        assert {"x", "x1", "y", "y1"} <= stored(db)

    @pytest.mark.parametrize("readable", [False, True])
    async def test_a_file_comes_back_into_it_only_with_the_access_of_today(self, synced, api, library, db, readable) -> None:
        """Bo may no longer open Keep. In that hour keep.pdf, which takes the access of Keep, returns, and top.pdf beside it."""
        own_access(api, library, "k", readers=(ANA, BO))
        library.changed(library.items["k"])
        library.delete("k1", "t1")
        assert await run(synced) == "succeeded" and readers_of(db, "k") == {"ana@contoso.com", "bo@contoso.com"}
        assert not {"k1", "t1"} & stored(db)
        library.restore("k1", "t1")
        library.changed(library.items["k"])
        only_ana = rest_results(role_assignment(ANA, "Read"))
        api.on("GET", roles_on("k"), only_ana if readable else REFUSED)

        assert await run(synced) == ("succeeded" if readable else "partial")

        assert "t1" in stored(db)
        assert ("k1" in stored(db)) is readable, "Keep still names Bo"
        api.on("GET", roles_on("k"), only_ana)
        assert await run(synced) == "succeeded"
        assert "k1" in stored(db) and readers_of(db, "k") == {"ana@contoso.com"}

    @pytest.mark.parametrize("filtered", [False, True], ids=["no filter", "filter"])
    async def test_nor_when_something_in_it_is_refused_as_well(self, synced, api, library, db, filtered) -> None:
        """second.pdf in Keep is refused for good, so Keep, restored, is stored without its eTag and listed in every run. Then Bo is
        taken off Keep, in an hour in which Keep cannot be read either and keep.pdf, which takes its access, returns."""
        if filtered:
            set_filter(synced, f"{DRIVE_ID}:x")
        library.add(file("k2", "second.pdf", "k"))
        own_access(api, library, "k", "k2", readers=(ANA, BO))
        library.delete("k")
        assert await run(synced) == "succeeded" and not {"k", "k1", "k2"} & stored(db)
        library.restore("k")
        api.on("GET", roles_on("k2"), REFUSED)
        assert await run(synced) == "partial"
        assert readers_of(db, "k") == {"ana@contoso.com", "bo@contoso.com"} and db.records["k"].external_revision_id is None
        library.delete("k1")
        assert await run(synced) == "partial" and "k1" not in stored(db)

        library.restore("k1")
        api.on("GET", roles_on("k"), REFUSED)
        assert await run(synced) == "partial" and "k1" not in stored(db), "Keep still names Bo"

        api.on("GET", roles_on("k"), rest_results(role_assignment(ANA, "Read")))
        assert await run(synced) == "partial" and "k1" in stored(db) and readers_of(db, "k") == {"ana@contoso.com"}


async def test_the_list_of_deleted_accounts_holds_nothing_back(api, library, db, checkpoints, monkeypatch) -> None:
    """While it is refused, whom SharePoint names by address alone gets no access, wherever something comes back."""
    save, deleted = db.on_new_app_users, "/v1.0/directory/deletedItems/graph.user"
    connector = await ready_connector(api, db, checkpoints)

    async def on_new_app_users(users: list[Any]) -> None:  # as the processor: the accounts are admitted first
        await connector.source_accounts.before_link(users, lambda: save(users))

    monkeypatch.setattr(db, "on_new_app_users", on_new_app_users)
    db.keep_trash()
    own_access(api, library, "t1")
    api.on("GET", deleted, REFUSED)
    assert await run(connector) == "partial"
    library.delete("k", "t1")
    assert await run(connector) == "partial" and not {"k", "t1"} & stored(db)
    library.restore("k", "t1")

    assert await run(connector) == "partial"

    assert {"k", "k1", "t1"} <= stored(db) and readers_of(db, "t1") == set()
    listed = library.asked().count(None)
    api.on("GET", deleted, page([]))
    assert await run(connector) == "succeeded"
    assert readers_of(db, "t1") == {"ana@contoso.com"}, "the first run that can ask gives it"
    assert await run(connector) == "succeeded" and library.asked().count(None) == listed + 1


async def test_a_folder_of_the_filter_that_cannot_be_read_holds_up_only_the_filter(synced, library, db) -> None:
    library.delete("t1")
    assert await run(synced) == "succeeded"
    set_filter(synced, f"{DRIVE_ID}:x")
    answer = read_of(TREE["x"][0])
    library.serve("x", REFUSED)
    library.restore("t1")

    assert await run(synced) == "partial"
    assert {"t1", "x", "x1", "y", "y1"} <= stored(db), "nothing is removed on a guess"

    library.serve("x", answer)
    assert await run(synced) == "succeeded"
    assert not {"x", "x1", "y", "y1"} & stored(db) and "t1" in stored(db)


@pytest.mark.parametrize("unread", ["/v1.0/sites", "/v1.0/users"])
async def test_what_may_concern_everything_fails_the_run_and_nothing_comes_back(synced, api, library, db, checkpoints, unread) -> None:
    library.delete("t1")
    await run(synced)
    library.restore("t1")
    before = stored(db)
    api.on("GET", unread, REFUSED)

    assert await run(synced) == "failed"

    assert stored(db) == before and token(checkpoints) == "d1"


@pytest.mark.parametrize("where", ["a file", "a file in what comes back", "a whole site"])
async def test_a_fault_of_our_own_fails_the_run_but_holds_up_nothing_else(synced, api, library, db, monkeypatch, where) -> None:
    """Nobody at Microsoft can put it right, so it must not pass for a part that is only closed."""
    library.add(file("bad", "bad.pdf", "k" if where == "a file in what comes back" else "root-item"))
    library.delete("k")
    list_ops(api, "o1", gone("o1"))
    assert await run(synced) == "succeeded" and not {"k", "o1"} & stored(db)
    library.restore("k")
    library.changed({**library.items["bad"], "eTag": "e2"})
    list_ops(api, "o-next", ops_file("o1", "ops.pdf"))
    create, site_drives = synced._create_file_record, synced._process_site_drives

    async def fails(item: Any, *rest: Any) -> Any:  # noqa: ANN401
        return None if item.id == "bad" and where != "a whole site" else await create(item, *rest)

    async def site_fails(site_id: str, *rest: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if site_id == SITE_ID and where == "a whole site":
            raise ValueError(site_id)
        async for written in site_drives(site_id, *rest, **kwargs):
            yield written

    monkeypatch.setattr(synced, "_create_file_record", fails)
    monkeypatch.setattr(synced, "_process_site_drives", site_fails)

    assert await run(synced) == "failed" and synced._health.error_class == "internal"

    assert "o1" in stored(db) and ({"k", "k1"} <= stored(db)) is (where != "a whole site")


async def test_a_fault_of_our_own_that_is_only_noted_does_not_fail_the_run(synced, monkeypatch) -> None:
    """A note (``SyncHealth.note``) gives the class of what failed and names no part: nothing was left out."""
    pages = synced._list_site_pages

    async def noted(site_id: str) -> Any:  # noqa: ANN401
        synced._note_unreadable(ValueError(site_id))
        return await pages(site_id)

    monkeypatch.setattr(synced, "_list_site_pages", noted)

    assert await run(synced) == "succeeded"


@pytest.mark.parametrize("by", ["folder_ids", "created_by"])
async def test_a_removal_our_store_refuses_holds_up_nothing_else(synced, api, library, db, monkeypatch, by) -> None:
    """A changed filter leaves x1.pdf out, and the store will not let go of it. The run fails for that, and ops.pdf is back all the same."""
    library.items["x1"]["createdBy"] = {"user": {"id": "u2", "email": "bo@contoso.com"}}
    api.on("GET", "/v1.0/users", page([{"id": f"u{n}", "displayName": who, "mail": f"{who}@contoso.com", "accountEnabled": True}
                                        for n, who in enumerate(("ana", "bo"), 1)], count=2))
    list_ops(api, "o1", gone("o1"))
    assert await run(synced) == "succeeded" and "o1" not in stored(db)
    list_ops(api, "o-next", ops_root_item(), ops_file("o1", "ops.pdf"), whole=True)
    value = f"{DRIVE_ID}:x" if by == "folder_ids" else "bo@contoso.com"
    set_filter(synced, **{by: {"operator": "not_in", "type": "list", "value": [value]}})
    library.changed(library.items["x1"])
    remove, kept = db.on_record_deleted, db.records["x1"].id

    async def refuses(record_id: str, **kwargs: Any) -> None:  # noqa: ANN401
        if record_id == kept:
            raise ValueError("refused")
        await remove(record_id, **kwargs)

    monkeypatch.setattr(db, "on_record_deleted", refuses)

    assert await run(synced) == "failed"

    assert "x1" in stored(db), synced._health.problems
    assert "o1" in stored(db), synced._health.problems
    assert any("not" in problem and "removed" in problem for problem in synced._health.problems)


async def test_a_name_that_ends_in_a_dot_has_no_extension(synced, library, db, checkpoints) -> None:
    """Such a file is left out as any other without one. It failed every run."""
    library.add(file("m", "Minutes 12.03."))
    library.add(file("m2", "Minutes 12.03.pdf"))

    assert await run(synced) == "succeeded"

    assert "m2" in stored(db) and "m" not in stored(db) and token(checkpoints) == "d2"


class TestTheServiceStops:
    """In the hour in which Keep comes back, top.pdf and the page beside it, while Ops is closed. One file in Keep can be read or
    not. The service stops before each write in turn, and the next run goes on."""

    WRITES = ("on_new_record_groups", "on_new_user_groups", "on_new_records", "on_record_metadata_update", "on_updated_record_permissions")
    COUNTS = {"refused": 11, "readable": 12}

    @pytest.fixture
    async def returning(self, synced: SharePointConnector, api: Any, library: Eng, db: Any, k1: str) -> SharePointConnector:  # noqa: ANN401
        library.add(file("k2", "second.pdf", "k"))
        own_access(api, library, "k1")
        assert await run(synced) == "succeeded"
        close_ops(api)
        library.delete("k", "t1")
        api.on("GET", PAGES, page([]))
        assert await run(synced) == "partial" and not {"k", "k1", "k2", "t1", "home"} & stored(db)
        library.restore("k", "t1")
        api.on("GET", PAGES, page([site_page("home", "Home")]))
        if k1 == "refused":
            api.on("GET", roles_on("k1"), REFUSED)
        return synced

    @classmethod
    def before_write(cls, connector: SharePointConnector, db: Any, patch: pytest.MonkeyPatch, number: int = 0) -> list[str]:  # noqa: ANN401
        """The writes from here on, by name; the service stops before this one."""
        seen: list[str] = []
        for holder, name in [*((db, write) for write in cls.WRITES), (connector.drive_delta_sync_point, "update_sync_point")]:
            write = getattr(holder, name)

            async def written(*args: Any, _name: str = name, _write: Any = write, **kwargs: Any) -> Any:  # noqa: ANN401
                if len(seen) + 1 == number:
                    raise asyncio.CancelledError
                result = await _write(*args, **kwargs)
                seen.append(_name)
                return result

            patch.setattr(holder, name, written)
        return seen

    @pytest.mark.parametrize("k1", COUNTS)
    async def test_the_hour_has_these_writes(self, returning, db, monkeypatch, k1) -> None:
        seen = self.before_write(returning, db, monkeypatch)
        assert await run(returning) == "partial"
        assert len(seen) == self.COUNTS[k1], "each of them is a stop in the next test"
        assert {"k", "k2", "t1", "home"} <= stored(db) and ("k1" in stored(db)) is (k1 == "readable")

    @pytest.mark.parametrize(("k1", "number"), [(k1, n) for k1, count in COUNTS.items() for n in range(1, count + 1)])
    async def test_the_next_run_goes_on(self, returning, db, k1, number) -> None:
        whole = {"k", "k2", "t1", "home", "o1"} | ({"k1"} if k1 == "readable" else set())
        with pytest.MonkeyPatch.context() as patched:
            seen = self.before_write(returning, db, patched, number)
            with pytest.raises(asyncio.CancelledError):
                await run(returning)
            assert len(seen) == number - 1
        assert stored(db) & {*whole, "k1"} <= whole, "nothing is there that a whole run would not have written"

        assert await run(returning) == "partial"

        assert stored(db) & {*whole, "k1"} == whole


async def test_a_first_sync_that_was_stopped_goes_on_with_the_library_it_stopped_in(api, library, db, checkpoints) -> None:
    def stops(_: object) -> None:
        raise asyncio.CancelledError

    api.on("GET", delta_path(OPS_DRIVE, OPS_ID), stops)
    with pytest.raises(asyncio.CancelledError):
        await run(await ready_connector(api, db, checkpoints))
    list_ops(api, None, ops_root_item(), ops_file("o1", "ops.pdf"))
    assert "o1" not in stored(db)

    assert await run(await ready_connector(api, db, checkpoints)) == "succeeded"

    assert library.asked() == [None, "d0"], "Eng was through, and is not read from its beginning again"
    assert {*TREE, "o1"} <= stored(db)


class TestAFullSync:
    """Excluded was deleted at the source since the last run, with all that is in it, and an Entra group, which only the clean-up at
    the end of a full sync takes away."""

    GONE = {f"{RECORDS}/{item_id}" for item_id in ("x", "x1", "y", "y1")} | {f"{USER_GROUPS}/g-old"}
    OPS_LIBRARY = {f"{RECORD_GROUPS}/{OPS_DRIVE}", f"{RECORDS}/{OPS_DRIVE}:root:root-ops", f"{RECORDS}/o1"}

    @pytest.fixture
    async def tidied(self, synced: SharePointConnector, api: Any, library: Eng, db: Any) -> SharePointConnector:  # noqa: ANN401
        TestWhoMayOpenAPart.members(api, ANA)
        own_access(api, library, "k1")
        library.changed(library.items["k1"])
        assert await run(synced) == "succeeded" and readers_of(db, "k1") == {"ana@contoso.com"}
        library.delete("x")
        db.user_groups["g-old"] = ["bo@contoso.com"]
        return synced

    async def test_a_closed_site_loses_nothing_and_the_rest_that_is_gone_goes(self, tidied, api, db, checkpoints) -> None:
        close_ops(api)

        assert await run_full_sync(tidied, db, checkpoints) == self.GONE

        coverage = tidied.full_sync_coverage()
        assert (coverage.complete, coverage.read_failed) == (True, True), "it removes what it did not see, and is no success"

    async def test_with_all_of_it_read_it_is_a_success(self, tidied, db, checkpoints) -> None:
        assert await run_full_sync(tidied, db, checkpoints) == self.GONE
        coverage = tidied.full_sync_coverage()
        assert (coverage.complete, coverage.read_failed) == (True, False)

    @pytest.mark.parametrize("unread", ["a file", "an edited file", "a page", "the list of pages", "the people in a group"])
    async def test_what_is_unread_is_kept_and_a_changed_filter_applies_beside_it(self, tidied, api, library, db, checkpoints, unread) -> None:
        """Its library or site is kept as it is stored. top.pdf, which a changed date filter leaves out, goes when it is listed."""
        library.items["t1"]["lastModifiedDateTime"] = "2024-07-01T10:00:00Z"
        set_filter(tidied, modified={"operator": "is_before", "type": "datetime", "value": {"start": None, "end": JUNE_2024}})
        kept = f"{USER_GROUPS}/{SITE_ID}-5" if unread == "the people in a group" else f"{RECORDS}/{'home' if 'page' in unread else 'k1'}"
        if unread == "an edited file":
            library.items["k1"] = {**library.items["k1"], "eTag": "e2", "name": "renamed.pdf"}
        api.on("GET", {"a page": "/sites/eng/_api/web/GetList('/sites/eng/SitePages')", "the list of pages": PAGES,
                       "the people in a group": f"{SITE_REST}/sitegroups/GetById(5)/users"}.get(unread, roles_on("k1")), REFUSED)

        gone = await run_full_sync(tidied, db, checkpoints)

        assert gone == self.GONE | {f"{RECORDS}/t1"} and kept not in gone
        assert tidied.full_sync_coverage().read_failed is True
        assert readers_of(db, "k1") == {"ana@contoso.com"} and db.user_groups[f"{SITE_ID}-5"] == ["ana@contoso.com"]
        assert db.records["k1"].record_name == ("renamed.pdf" if unread == "an edited file" else "keep.pdf")

    async def test_a_fault_of_our_own_fails_it_and_the_rest_that_is_gone_goes(self, tidied, api, library, db, checkpoints, monkeypatch) -> None:
        library.items["t1"]["lastModifiedDateTime"] = "2024-07-01T10:00:00Z"
        set_filter(tidied, modified={"operator": "is_before", "type": "datetime", "value": {"start": None, "end": JUNE_2024}})
        api.on("GET", PAGES, page([site_page("home", "Edited", "pe2")]))
        monkeypatch.setattr(tidied, "_create_page_record", AsyncMock(return_value=None))

        assert await run_full_sync(tidied, db, checkpoints) == self.GONE | {f"{RECORDS}/t1"}

        with pytest.raises(SharePointSyncIncomplete, match="could not be mapped"):
            tidied._health.raise_if_incomplete()

    async def test_a_library_it_could_not_list_is_kept_whole(self, tidied, api, db, checkpoints) -> None:
        api.on("GET", delta_path(), REFUSED)
        list_ops(api, None, ops_root_item())
        api.on("GET", f"/v1.0/drives/{OPS_DRIVE}/items/o1", graph_error(404, "itemNotFound"))

        gone = await run_full_sync(tidied, db, checkpoints)

        assert gone == {f"{RECORDS}/o1", f"{USER_GROUPS}/g-old"}, "what is gone from it waits for a run that lists it"
        coverage = tidied.full_sync_coverage()
        assert (coverage.complete, coverage.read_failed) == (True, True)

    @pytest.mark.parametrize("left_out", [False, True], ids=["", "a filter leaves it out"])
    async def test_a_library_microsoft_does_not_answer_for_is_kept(self, tidied, api, db, checkpoints, left_out) -> None:
        api.on("GET", drive_path(OPS_ID), page([]))
        api.on("GET", f"/v1.0/drives/{OPS_DRIVE}", REFUSED)
        if left_out:
            set_filter(tidied, drive_ids={"operator": "not_in", "type": "list", "value": [f"{SITE_URL}/Ops Docs".removeprefix("https://").lower()]})

        assert await run_full_sync(tidied, db, checkpoints) == self.GONE | (self.OPS_LIBRARY if left_out else set())

        assert tidied.full_sync_coverage().read_failed is not left_out

    @pytest.mark.parametrize("pages", ["read", "refused"])
    async def test_a_library_that_is_gone_is_not_kept_with_its_site(self, tidied, api, db, checkpoints, monkeypatch, pages) -> None:
        """Its removal broke off, so it is still stored, and nobody may open it any longer."""
        api.on("GET", drive_path(OPS_ID), page([]))
        api.on("GET", f"/v1.0/drives/{OPS_DRIVE}", graph_error(404, "itemNotFound"))
        monkeypatch.setattr(db, "on_record_group_deleted", AsyncMock(return_value=False))
        if pages == "refused":
            api.on("GET", f"/v1.0/sites/{OPS_ID}/pages", CLOSED)

        gone = await run_full_sync(tidied, db, checkpoints)

        assert gone == self.GONE | self.OPS_LIBRARY
        assert tidied.full_sync_coverage().read_failed is (pages == "refused")
        assert db.on_record_group_deleted.await_count == 2

        serve_ops(api)
        api.on("GET", delta_path(OPS_DRIVE, OPS_ID), REFUSED)
        assert not self.OPS_LIBRARY & await run_full_sync(tidied, db, checkpoints), "it is back, and only its changes are unread"

    @pytest.mark.parametrize("refused", [False, True], ids=["it is there", "refused"])
    async def test_a_page_the_list_leaves_out_is_kept(self, tidied, api, db, checkpoints, refused) -> None:
        """Only Microsoft's "not found" for the page itself says that it is gone."""
        api.on("GET", PAGES, page([]))
        api.on("GET", f"{PAGES}/home", REFUSED if refused else site_page("home", "Home"))

        assert await run_full_sync(tidied, db, checkpoints) == self.GONE

        assert tidied.full_sync_coverage().read_failed is refused


class Hours:
    """One run after the other as the platform starts them, an hour apart: a full sync when it is asked for or still owed, else an
    hourly one. What the clean-up after a full sync takes is taken from the store."""

    def __init__(self, connector: SharePointConnector, db: Any, checkpoints: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
        self.connector, self.db, self.checkpoints, self.graph, self.owed, self.now = connector, db, checkpoints, None, False, 1_800_000_000_000
        for module in (type(connector).__module__, BaseConnector.__module__):  # its runs, and its notices
            monkeypatch.setattr(f"{module}.get_epoch_timestamp_in_ms", lambda: self.now)

        async def watched(connector: Any, connector_id: str, graph: Any, *args: Any, **more: Any) -> None:  # noqa: ANN401
            self.graph = graph
            await run_sync_task(connector, connector_id, graph, *args, **more)

        monkeypatch.setattr(online_sync, "run_sync_task", watched)

    async def run(self, *, full: bool = False) -> str:
        self.now += 3_600_000
        if not (full or self.owed):
            return await run(self.connector)
        shelves = {RECORDS: self.db.records, RECORD_GROUPS: self.db.record_groups, USER_GROUPS: self.db.user_groups}
        gone: set[str] = set()
        with contextlib.suppress(ODataError):  # without the list of people a run breaks off, and nothing is cleaned up
            gone = await run_full_sync(self.connector, self.db, self.checkpoints)
        for node in gone:
            collection, _, key = node.partition("/")
            shelves[collection].pop(key, None)
        written = {key: value for call in self.graph.update_node.await_args_list for key, value in call.args[2].items()}
        self.owed = written.get(ConnectorStateKeys.PENDING_FULL_SYNC) is True
        return f"full, {written[ConnectorStateKeys.LAST_SYNC_OUTCOME]}"


class TestTheHoursAfterAFullSync:
    """A full sync forgets which libraries a site had, how often a group was refused, and the place in the list of group changes.
    One with a gap is not repeated, so what goes at the source meanwhile has to go in the hours after it."""

    NOT_THERE = graph_error(404, "itemNotFound")

    @pytest.fixture
    def hours(self, synced: SharePointConnector, db: Any, checkpoints: Any, monkeypatch: pytest.MonkeyPatch) -> Hours:  # noqa: ANN401
        db.user_groups["g-old"] = ["bo@contoso.com"]  # an Entra group deleted at the source: only a clean-up takes it
        return Hours(synced, db, checkpoints, monkeypatch)

    async def open_without_its_library(self, hours: Hours, api: Any, answer: Any) -> None:  # noqa: ANN401
        close_ops(api)
        assert [await hours.run(full=True), await hours.run()] == ["full, partial", "partial"]
        serve_ops(api)
        api.on("GET", drive_path(OPS_ID), page([drive_payload("b!ops-pages", "SitePages")]))  # every site has this one
        api.on("GET", f"/v1.0/drives/{OPS_DRIVE}", answer)

    @pytest.mark.parametrize(("answer", "ends", "stays"), [
        (NOT_THERE, "succeeded", False), (REFUSED, "partial", True), ({"id": OPS_DRIVE}, "succeeded", True)], ids=["gone", "refused", "hidden"])
    async def test_a_library_that_goes_while_its_site_is_closed(self, hours, api, db, answer, ends, stays) -> None:
        await self.open_without_its_library(hours, api, answer)

        assert await hours.run() == ends and ("o1" in stored(db)) is stays
        told = await hours.connector._named(hours.connector._health.summary())
        assert told == ("" if ends == "succeeded" else f"library Ops Docs ({SITE_URL}/Ops Docs): neither listed nor readable")

        api.on("GET", f"/v1.0/drives/{OPS_DRIVE}", self.NOT_THERE)
        assert await hours.run() == "succeeded" and "o1" not in stored(db), "it is remembered now"

    @pytest.mark.parametrize("ops", [close_ops, lambda _: None], ids=["another site closed", "all else read"])
    @pytest.mark.parametrize(("operator", "named", "lets_in"), [
        ("in", "m", {"n", "m", "m1"}), ("not_in", "x", {"k", "k1", "t1", "n", "m", "m1"})], ids=["in", "not in"])
    async def test_a_folder_filter_it_could_not_apply_is_applied_by_the_first_run_that_can(
        self, hours, api, library, db, operator, named, lets_in, ops,
    ) -> None:
        """A change of the filter owes a full sync, and in it the folder cannot be read. New, which holds Deep, was never synced: with
        In it is kept only as it lies above the chosen one. The library is read from its beginning once more, and not again."""
        for item in (folder("n", "New"), folder("m", "Deep", "n"), file("m1", "m1.pdf", "m")):
            library.add(item)
            library.serve(item["id"], read_of(item, library.path_of(item["parentReference"]["id"])))
        if operator == "in":
            set_filter(hours.connector, f"{DRIVE_ID}:k", operator="in")
            assert await hours.run(full=True) == "full, succeeded" and stored(db) & set(library.items) == {"k", "k1"}
        set_filter(hours.connector, f"{DRIVE_ID}:{named}", operator=operator)
        readable = read_of(library.items[named], library.path_of(library.items[named]["parentReference"]["id"]))
        library.serve(named, REFUSED)
        ops(api)
        assert [await hours.run(full=True), await hours.run()] == ["full, partial", "partial"]
        assert library.asked()[-1] is not None, "while it waits an hour reads only the changes"
        library.serve(named, readable)

        await hours.run()

        assert stored(db) & set(library.items) == lets_in
        asked = len(library.asked())
        await hours.run()
        assert None not in library.asked()[asked:]

    async def test_a_folder_filter_that_changed_is_applied_although_nothing_was_forgotten(self, hours, api, library, db) -> None:
        """The platform could not delete the notes before the full sync, so the library goes on from its link. Ops is closed."""
        close_ops(api)
        set_filter(hours.connector, f"{DRIVE_ID}:x")
        assert await hours.run(full=True) == "full, partial" and stored(db) & set(TREE) == {"k", "k1", "t1"}
        set_filter(hours.connector, f"{DRIVE_ID}:k")

        assert await hours.run() == "partial" and stored(db) & set(TREE) == {"x", "x1", "y", "y1", "t1"}

    @pytest.mark.parametrize("full", [True, False], ids=["in the full sync", "in an hour"])
    @pytest.mark.parametrize("by", ["folder_ids", "created_by"])
    async def test_what_the_store_would_not_remove_for_a_filter_is_removed_later(self, hours, api, library, db, monkeypatch, full, by) -> None:
        """A changed filter leaves x1.pdf out, and the store will not let go of it. Ops stays closed, so no run reads everything."""
        library.items["x1"]["createdBy"] = {"user": {"id": "u2", "email": "bo@contoso.com"}}
        api.on("GET", "/v1.0/users", page([{"id": f"u{n}", "displayName": who, "mail": f"{who}@contoso.com", "accountEnabled": True}
                                            for n, who in enumerate(("ana", "bo"), 1)], count=2))
        close_ops(api)
        assert await hours.run() == "partial" and "x1" in stored(db)
        value = f"{DRIVE_ID}:x" if by == "folder_ids" else "bo@contoso.com"
        set_filter(hours.connector, **{by: {"operator": "not_in", "type": "list", "value": [value]}})
        remove, kept = db.on_record_deleted, db.records["x1"].id

        async def refuses(record_id: str, **kwargs: Any) -> None:  # noqa: ANN401
            if record_id == kept:
                raise ValueError("refused")
            await remove(record_id, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(db, "on_record_deleted", refuses)
            assert await hours.run(full=full) == ("full, failed" if full else "failed") and "x1" in stored(db)

        assert await hours.run() == "partial" and "x1" not in stored(db)

    @pytest.mark.parametrize("when", ["the folder was unread for an hour", "the filter was applied before the libraries noted it"])
    async def test_otherwise_a_folder_filter_has_nothing_read_from_the_beginning(self, hours, library, db, checkpoints, when) -> None:
        set_filter(hours.connector, f"{DRIVE_ID}:x")
        assert await hours.run(full=True) == "full, succeeded" and stored(db) & set(TREE) == {"k", "k1", "t1"}
        asked = len(library.asked())
        if when == "the folder was unread for an hour":
            library.serve("x", REFUSED)
            library.changed({**library.items["t1"], "eTag": "e2"})
            assert await hours.run() == "partial"
            library.serve("x", read_of(TREE["x"][0]))
        else:
            assert checkpoints.values_for(f"{SITE_ID}/{DRIVE_ID}").pop("filters")

        assert [await hours.run(), await hours.run()] == ["succeeded"] * 2

        assert None not in library.asked()[asked:] and stored(db) & set(TREE) == {"k", "k1", "t1"}

    async def test_a_file_that_goes_before_it_is_asked_for_until_microsoft_answers(self, hours, api, library, db, checkpoints) -> None:
        """The full sync does not find it in the list, and only a 404 for the file itself says that it is gone. Without an answer the
        run is no success, and each of the next four asks again; then it is asked for once a day."""
        library.delete("t1")
        library.serve("t1", REFUSED)
        ends, asked = [await hours.run(full=True)], [0]
        assert checkpoints.values_for(f"{SITE_ID}/{DRIVE_ID}")["owed"][2] == 0, "a file gives nobody access to another one"
        for hour in range(1, 31):
            before = len(api.calls("GET", f"/v1.0/drives/{DRIVE_ID}/items/t1"))
            ends.append(await hours.run())
            asked += [hour] if len(api.calls("GET", f"/v1.0/drives/{DRIVE_ID}/items/t1")) > before else []
        assert ends == ["full, partial"] + ["partial"] * 30 and "t1" in stored(db)
        assert asked == [0, 1, 2, 3, 4, 28]

        library.serve("t1", self.NOT_THERE)
        assert [await hours.run() for _ in range(22)] == ["partial"] * 21 + ["succeeded"]
        assert "t1" not in stored(db)

    @pytest.mark.parametrize(("refused", "gone_in"), [(2, 2), (4, 4), (6, 52)], ids=["twice", "four times", "six times"])
    async def test_a_folder_that_went_goes_with_the_first_answer(self, hours, api, library, db, refused, gone_in) -> None:
        """Until then those who could open what is in it still can. Beside it a site stays closed, so no run reads everything."""
        close_ops(api)
        library.delete("k")
        ends: list[str] = []
        asked: set[int] = set()  # the runs that asked

        def answer(_request: httpx.Request) -> Any:  # noqa: ANN401
            asked.add(len(ends))
            return REFUSED if len(asked) <= refused else self.NOT_THERE

        for item_id in ("k", "k1"):
            library.serve(item_id, answer)

        ends.append(await hours.run(full=True))
        while len(ends) <= gone_in:
            assert {"k", "k1"} <= stored(db)
            ends.append(await hours.run())

        assert not {"k", "k1"} & stored(db) and ends == ["full, partial"] + ["partial"] * gone_in

    async def test_a_page_missing_from_its_list_is_asked_for_in_every_run(self, hours, api, db) -> None:
        """One question, as for a library; the list of pages is read in every run anyway."""
        api.on("GET", PAGES, page([]))
        api.on("GET", f"{PAGES}/home", REFUSED)
        assert [await hours.run(), await hours.run()] == ["partial"] * 2 and "home" in stored(db)

        api.on("GET", f"{PAGES}/home", self.NOT_THERE)
        assert await hours.run() == "succeeded" and "home" not in stored(db)

    async def test_it_goes_an_hour_later_when_our_store_could_not_name_it(self, hours, api, db, monkeypatch) -> None:
        await self.open_without_its_library(hours, api, self.NOT_THERE)
        with monkeypatch.context() as broken:
            broken.setattr(hours.connector, "_stored_record_groups", AsyncMock(side_effect=RuntimeError("store down")))
            assert await hours.run() == "failed" and "o1" in stored(db)

        assert await hours.run() == "succeeded" and "o1" not in stored(db)

    @pytest.mark.parametrize("cut", ["once", "twice", "under a folder filter", "after the saved link was refused"])
    async def test_a_listing_that_was_cut_starts_over(self, hours, library, db, cut) -> None:
        """Keep goes at the source, and what changed since then does not name it: only a listing that gets through in one run says so."""
        if cut == "under a folder filter":
            set_filter(hours.connector, f"{DRIVE_ID}:x")
            assert await hours.run(full=True) == "full, succeeded"
        library.per_page, library.refuse, library.expired = 2, 4, "refused" in cut
        library.delete("k")
        if library.expired:
            assert await hours.run() == "partial"
        else:
            assert await hours.run(full=True) == "full, partial"
        if cut == "twice":
            assert await hours.run() == "partial"
        assert {"k", "k1"} <= stored(db)

        library.refuse = 1_000
        asked = len(library.asked())
        assert await hours.run() == "succeeded"
        assert None in library.asked()[asked:] and not {"k", "k1"} & stored(db)
        library.expired, asked = False, len(library.asked())
        assert await hours.run() == "succeeded" and len(library.asked()) == asked + 1, "and then only what changed"

    async def test_a_file_refused_on_a_later_page_hides_no_change_on_an_earlier_one(self, hours, api, library, db) -> None:
        """y1.pdf, on the last page, is refused for good. Hours after a full sync Bo is taken off keep.pdf and top.pdf is deleted."""
        own_access(api, library, "k1", "y1", readers=(ANA, BO))
        library.changed(library.items["k1"], library.items["y1"])
        assert await hours.run() == "succeeded" and readers_of(db, "k1") == {"ana@contoso.com", "bo@contoso.com"}
        library.per_page = 2
        api.on("GET", roles_on("y1"), REFUSED)
        assert [await hours.run(full=True), await hours.run()] == ["full, partial", "partial"]

        api.on("GET", roles_on("k1"), rest_results(role_assignment(ANA, "Read")))
        library.changed(library.items["k1"])
        library.delete("t1")
        assert await hours.run() == "partial"
        assert readers_of(db, "k1") == {"ana@contoso.com"} and "t1" not in stored(db)

    @pytest.mark.parametrize("unread", ["/v1.0/users", "/v1.0/sites", "/v1.0/groups", GROUPS_DELTA])
    async def test_one_that_may_have_missed_anything_is_owed_until_it_gets_through(self, hours, api, db, unread) -> None:
        """Ops is deleted while it lasts, and so is an Entra group that the first of them still read."""
        people = next(answer for _, path, answer in api._routes if path == "/v1.0/users")
        api.on("GET", unread, REFUSED)
        assert [await hours.run(full=True), await hours.run(), await hours.run()] == ["full, failed"] * 3
        assert "o1" in stored(db) and "g-old" in db.user_groups
        api.on("GET", f"/v1.0/sites/{OPS_ID}", self.NOT_THERE)
        for path, answer in (("/v1.0/users", people), ("/v1.0/sites", page([])), ("/v1.0/groups", page([])),
                             (GROUPS_DELTA, page([], delta_link=f"{GRAPH}/groups/delta?$deltatoken=D3"))):
            api.on("GET", path, answer)

        assert [await hours.run(), await hours.run()] == ["full, succeeded", "succeeded"]

        assert "o1" not in stored(db) and "g-old" not in db.user_groups

    @pytest.mark.parametrize("limit", [None, "creator_only"], ids=["", "licence"])
    @pytest.mark.parametrize(("before", "ends"), [(0, ["failed", "failed", "partial"]), (3, ["partial"])], ids=["from now on", "for long"])
    async def test_a_group_refused_for_good_holds_it_up_three_times_at_most(self, hours, api, db, before, ends, limit) -> None:
        TestAnEntraGroupThatIsRefused.served(api)
        assert await hours.run() == "succeeded"
        TestAnEntraGroupThatIsRefused.refused(api)
        for _ in range(before):
            await hours.run()
        db.access_limit = limit

        assert [await hours.run(full=True) for _ in ends] == [f"full, {end}" for end in ends]

        assert "g-old" not in db.user_groups and db.user_groups[TestAnEntraGroupThatIsRefused.GROUP] == []
        assert await hours.run() == "partial", "and no other is owed"


class TestAListOfChangesOfSeveralPages:
    """Two links are saved: where it began, and the page it has come to."""

    async def test_a_file_refused_on_its_second_page_hides_nothing_that_changes_later(self, synced, api, library, db) -> None:
        own_access(api, library, "k1", "y1", readers=(ANA, BO))
        library.changed(library.items["k1"], library.items["y1"])
        assert await run(synced) == "succeeded" and readers_of(db, "k1") == {"ana@contoso.com", "bo@contoso.com"}
        library.per_page = 2
        api.on("GET", roles_on("y1"), REFUSED)
        library.changed(library.items["t1"], library.items["x1"], library.items["y1"])
        assert [await run(synced), await run(synced)] == ["partial"] * 2

        api.on("GET", roles_on("k1"), rest_results(role_assignment(ANA, "Read")))
        library.changed(library.items["k1"])
        library.delete("t1")
        assert await run(synced) == "partial"
        assert readers_of(db, "k1") == {"ana@contoso.com"} and "t1" not in stored(db)

    async def test_nor_does_a_page_that_could_not_be_read(self, synced, api, library, db) -> None:
        """The run after it is a success, so by then all has to be right."""
        own_access(api, library, "k1", readers=(ANA, BO))
        library.per_page, library.refuse = 2, 2
        library.changed(library.items["k1"], library.items["t1"], library.items["x1"])
        assert await run(synced) == "partial" and readers_of(db, "k1") == {"ana@contoso.com", "bo@contoso.com"}
        library.refuse = 1_000
        api.on("GET", roles_on("k1"), rest_results(role_assignment(ANA, "Read")))
        library.changed(library.items["k1"])

        assert await run(synced) == "succeeded" and readers_of(db, "k1") == {"ana@contoso.com"}

    async def test_the_service_stops_between_two_pages(self, synced, api, library, db) -> None:
        """A new file is on the first page, and on the second its folder, off which Bo is taken. Until the next run Bo can open the
        file; that run reads both pages again, and what changed meanwhile on the first."""
        own_access(api, library, "k", readers=(ANA, BO))
        library.changed(library.items["k"])
        assert await run(synced) == "succeeded" and readers_of(db, "k") == {"ana@contoso.com", "bo@contoso.com"}
        library.per_page, library.refuse, library.stops = 2, 2, True
        api.on("GET", roles_on("k"), rest_results(role_assignment(ANA, "Read")))
        library.add(file("k2", "k2.pdf", "k"))
        library.changed(library.items["t1"], library.items["k"])
        with pytest.raises(asyncio.CancelledError):
            await synced.run_sync()
        assert "k2" in stored(db) and "bo@contoso.com" in readers_of(db, "k")

        library.refuse = 1_000
        library.delete("t1")
        assert await run(synced) == "succeeded"
        assert readers_of(db, "k") == {"ana@contoso.com"} and "k2" in stored(db) and "t1" not in stored(db)

    @pytest.mark.parametrize("refused", [False, True], ids=["", "with a refused file on its second page"])
    async def test_cut_in_every_run_it_gets_through_all_the_same(self, synced, api, library, db, refused) -> None:
        """Every run reads two pages of one file each, and Bo is taken off the last one. With a refused file each run begins at its page, so
        the rest follows as soon as a run gets to the end, and then the list starts over."""
        own_access(api, library, "k1", "x1", readers=(ANA, BO))
        library.changed(library.items["k1"], library.items["x1"])
        assert await run(synced) == "succeeded" and readers_of(db, "k1") == {"ana@contoso.com", "bo@contoso.com"}
        named = ("t1", "x1", "y1", "x", "k1")
        for item_id in named[:3]:
            library.items[item_id] = {**library.items[item_id], "eTag": "e2", "name": f"new {item_id}.pdf"}
        api.on("GET", roles_on("k1"), rest_results(role_assignment(ANA, "Read")))
        if refused:
            api.on("GET", roles_on("x1"), REFUSED)
        library.changed(*(library.items[item_id] for item_id in named))
        library.per_page, asked = 1, len(library.asked())
        for _ in range(2):
            library.pages_a_run = 2
            assert await run(synced) == "partial"
        assert readers_of(db, "k1") == {"ana@contoso.com", "bo@contoso.com"}
        library.pages_a_run = 1_000 if refused else 2

        assert await run(synced) == ("partial" if refused else "succeeded") and readers_of(db, "k1") == {"ana@contoso.com"}

        two, three, four, five = (f"d1-2-{page}" for page in (1, 2, 3, 4))
        again = [two, three, four, two, three, four, five] if refused else [three, four, five, five, "d2"]
        assert library.asked()[asked:] == ["d1", two, three, *again]
        library.pages_a_run, asked = 1_000, len(library.asked())
        await run(synced)
        assert library.asked()[asked:][:1] == ["d1" if refused else "d2"]

    async def test_a_page_that_an_older_version_saved_stays_while_a_file_on_it_is_refused(self, synced, api, library, checkpoints) -> None:
        """Nothing says where that list began. Without its page only the whole library could be listed, in every run."""
        library.per_page = 2
        own_access(api, library, "y1")
        api.on("GET", roles_on("y1"), REFUSED)
        library.changed(*(library.items[item_id] for item_id in ("k1", "t1", "x1", "y1")))
        checkpoints.values_for(f"{SITE_ID}/{DRIVE_ID}").update(deltaLink=None, nextLink=delta_url("d0-1-2"))
        asked = len(library.asked())

        assert [await run(synced), await run(synced)] == ["partial"] * 2
        assert library.asked()[asked:] == ["d0-1-2"] * 2

        own_access(api, library, "y1")
        assert await run(synced) == "succeeded" and library.asked()[asked + 2:] == ["d0-1-2", "d1"]

    async def test_after_a_removal_for_the_folder_filter_the_library_is_not_listed_from_its_beginning(self, synced, api, library, db, checkpoints) -> None:
        """Its link goes before the removal and comes back with the page, also when something on a later page cannot be read."""
        set_filter(synced, f"{DRIVE_ID}:x")
        assert await run_full_sync(synced, db, checkpoints) is not None and stored(db) & set(TREE) == {"k", "k1", "t1"}
        own_access(api, library, "t1")
        api.on("GET", roles_on("t1"), REFUSED)
        library.per_page, asked = 1, len(library.asked())
        library.items["k"] = {**library.items["k"], "parentReference": library.items["x1"]["parentReference"]}
        library.changed(library.items["k"], library.items["t1"])

        assert [await run(synced), await run(synced)] == ["partial"] * 2

        assert stored(db) & set(TREE) == {"t1"} and None not in library.asked()[asked:]


async def test_the_first_listing_of_a_library_starts_over_too(api, library, db, checkpoints) -> None:
    """What changes on the pages before the cut comes only with the link at the end: Bo is taken off keep.pdf between two runs."""
    connector = await ready_connector(api, db, checkpoints)
    own_access(api, library, "k1", readers=(ANA, BO))
    library.per_page, library.refuse = 2, 4
    assert await run(connector) == "partial" and library.asked() == [None, "page-0-2", "page-0-4"]
    assert readers_of(db, "k1") == {"ana@contoso.com", "bo@contoso.com"}

    api.on("GET", roles_on("k1"), rest_results(role_assignment(ANA, "Read")))
    library.changed(library.items["k1"])
    library.refuse = 1_000
    assert await run(connector) == "succeeded" and readers_of(db, "k1") == {"ana@contoso.com"}
    assert library.asked()[3:] == [None, "page-1-2", "page-1-4", "page-1-6"]
    assert await run(connector) == "succeeded" and library.asked()[7:] == ["d1"]


@pytest.mark.parametrize("before", ["the last release", "main"])
async def test_a_page_that_the_version_before_saved_is_not_the_end_of_it(synced, library, db, checkpoints, before) -> None:
    """Its listing from the beginning was cut at the last page, and it saved that one. Keep had gone before, which no page says. The first
    run after the update goes on from there and then lists the library from its beginning, once."""
    library.per_page = 2
    library.delete("k")
    link = checkpoints.values_for(f"{SITE_ID}/{DRIVE_ID}")
    link.update(deltaLink=None, nextLink=delta_url("page-1-4"))
    if before == "main":
        link.pop("readWith")
    else:
        link["readWith"] = [entry.replace(f"model:{PERMISSION_MODEL_VERSION}", "model:3") for entry in link["readWith"]]
    asked = len(library.asked())

    assert await run(synced) == "succeeded" and not {"k", "k1"} & stored(db)
    assert await run(synced) == "succeeded" and library.asked()[asked:] == ["page-1-4", None, "page-1-2", "page-1-4", "d1"]


class TestTheLicenceIsBack:
    """The full sync after which the licence limit goes: until then only the creator could open anything, by grants from before
    it lapsed. What cannot be read now does not open with the rest; one closed site would keep it shut for everybody."""

    OPS_CONTENT = TestAFullSync.OPS_LIBRARY | {f"{USER_GROUPS}/{OPS_ID}-6"}

    @pytest.fixture
    async def lapsed(self, synced: SharePointConnector, api: Any, library: Eng, db: Any) -> SharePointConnector:  # noqa: ANN401
        TestWhoMayOpenAPart.members(api, ANA, BO)
        own_access(api, library, "k1", "x1", readers=(ANA, BO))
        api.on("GET", f"{OPS_REST}/roleassignments", rest_results(role_assignment(BO, "Read")))
        api.on("GET", f"{OPS_REST}/sitegroups", rest_results(sp_group(6, "Ops Members")))
        api.on("GET", f"{OPS_REST}/sitegroups/GetById(6)/users", rest_results(BO))
        library.changed(library.items["k1"], library.items["x1"])
        assert await run(synced) == "succeeded"
        assert readers_of(db, "k1") == readers_of(db, "x1") == {"ana@contoso.com", "bo@contoso.com"}
        db.access_limit = "creator_only"
        return synced

    @staticmethod
    def may_open(db: Any, group: str) -> set[str]:  # noqa: ANN401
        return {grant.email or grant.external_id for grant in db.record_group_permissions[group]}

    async def test_a_closed_site_opens_with_the_first_good_read_and_the_rest_at_once(self, lapsed, api, db, checkpoints) -> None:
        close_ops(api)
        assert await run(lapsed) == "partial"
        assert self.may_open(db, OPS_ID) == {"bo@contoso.com"}, "an hourly run lifts no limit, so it takes nothing away"

        assert await run_full_sync(lapsed, db, checkpoints) == self.OPS_CONTENT

        assert lapsed.full_sync_coverage().complete is True, "so the limit goes"
        assert self.may_open(db, OPS_ID) == set() and self.may_open(db, SITE_ID) == {f"{SITE_ID}-5"}
        await notices_delivered(lapsed)
        hourly, full = (notice["message"] for notice in sent(lapsed, "could not read everything"))
        assert "were left as they were" in hourly
        assert "are closed for everybody; each opens again as soon as it can be read" in full

        db.access_limit = None
        serve_ops(api)
        api.on("GET", f"{OPS_REST}/roleassignments", rest_results(role_assignment(ANA, "Read")))
        assert await run(lapsed) == "succeeded"
        assert "o1" in stored(db) and self.may_open(db, OPS_ID) == {"ana@contoso.com"}

    @pytest.mark.parametrize(("own", "unread"), [(False, OPS_LIST_REST), (True, f"{OPS_LIST_REST}/roleassignments")], ids=["took its site's", "had its own"])
    async def test_a_library_and_a_file_that_cannot_be_read_stay_shut_too(self, lapsed, api, library, db, checkpoints, own, unread) -> None:
        """Also the file that was edited: its new text is no reason to open it. ops.pdf takes the access of its library, unless
        nobody can tell: which files have their own is read with the library."""
        api.on("GET", OPS_LIST_REST, rest_body({"HasUniqueRoleAssignments": own, **NO_DRAFTS}))
        api.on("GET", f"{OPS_LIST_REST}/roleassignments", rest_results(role_assignment(BO, "Read")))
        db.access_limit = None
        assert await run(lapsed) == "succeeded"
        assert db.record_groups[OPS_DRIVE].inherit_permissions is not own and self.may_open(db, OPS_DRIVE) == ({"bo@contoso.com"} if own else set())
        checkpoints.inheriting |= set() if own else {f"{RECORD_GROUPS}/{db.record_groups[OPS_DRIVE].id}"}  # the store's edge for it
        db.access_limit = "creator_only"
        library.items["x1"] = {**library.items["x1"], "eTag": "e2", "name": "renamed.pdf"}
        for path in (roles_on("k1"), roles_on("x1"), unread):
            api.on("GET", path, REFUSED)

        assert await run_full_sync(lapsed, db, checkpoints) == {f"{RECORDS}/{i}" for i in (["k1", "x1"] if own else ["k1", "x1", "o1"])}

        assert self.may_open(db, OPS_DRIVE) == set() and db.record_groups[OPS_DRIVE].inherit_permissions is False
        assert {"k", "x", "o1"} <= stored(db) and db.records["o1"].inherit_permissions is True

    @pytest.mark.parametrize(("unread", "shut"), [
        (delta_path(OPS_DRIVE, OPS_ID), {f"{RECORDS}/{OPS_DRIVE}:root:root-ops", f"{RECORDS}/o1"}),
        ("/sites/eng/_api/web/GetList('/sites/eng/SitePages')", {f"{RECORDS}/home"}),
        (f"{SITE_REST}/sitegroups/GetById(5)/users", {f"{USER_GROUPS}/{SITE_ID}-5"}),
    ], ids=["what is in a library", "a page", "the people in a group"])
    async def test_so_does_what_only_the_grants_of_before_would_open(self, lapsed, api, db, checkpoints, unread, shut) -> None:
        api.on("GET", unread, REFUSED)
        api.on("GET", PAGES, page([site_page("home", "Edited", "pe2")]))

        assert await run_full_sync(lapsed, db, checkpoints) == shut

        assert lapsed.full_sync_coverage().complete is True

    @pytest.mark.parametrize("there", [False, True], ids=["Microsoft does not say whether it is gone", "it is still there"])
    async def test_so_does_a_file_missing_from_the_list_until_it_is_listed_again(self, lapsed, library, db, checkpoints, there) -> None:
        item = library.items.pop("k1")
        library.serve("k1", read_of(item, "/Keep") if there else REFUSED)

        assert await run_full_sync(lapsed, db, checkpoints) == {f"{RECORDS}/k1"}

        assert lapsed.full_sync_coverage().complete is True
        await notices_delivered(lapsed)
        assert "are closed for everybody; each opens again as soon as it can be read" in sent(lapsed, "could not read everything")[-1]["message"]
        db.access_limit, db.record_permissions["k1"] = None, []  # as the full sync leaves both
        library.items["k1"] = item
        library.serve("k1", read_of(item, "/Keep"))
        assert await run(lapsed) == "succeeded"
        assert readers_of(db, "k1") == {"ana@contoso.com", "bo@contoso.com"}

    @pytest.mark.parametrize("there", [False, True], ids=["Microsoft does not say whether it is gone", "it is still there"])
    async def test_so_does_a_page_missing_from_the_list_until_it_is_listed_again(self, lapsed, api, db, checkpoints, there) -> None:
        api.on("GET", PAGES, page([]))
        api.on("GET", f"{PAGES}/home", site_page("home", "Edited", "pe2") if there else REFUSED)

        assert await run_full_sync(lapsed, db, checkpoints) == {f"{RECORDS}/home"}

        assert lapsed.full_sync_coverage().complete is True
        await notices_delivered(lapsed)
        assert "are closed for everybody; each opens again as soon as it can be read" in sent(lapsed, "could not read everything")[-1]["message"]
        db.access_limit, db.inherit_edges["home"] = None, False  # as the full sync leaves both
        api.on("GET", PAGES, page([site_page("home", "Home")]))
        assert await run(lapsed) == "succeeded" and db.inherit_edges["home"] is True

    async def test_a_reindex_afterwards_keeps_what_it_cannot_read(self, lapsed, api, library, db, checkpoints) -> None:
        """It goes through the same code between two runs, and nothing is opened there."""
        assert await run_full_sync(lapsed, db, checkpoints) == set()
        library.items["k1"] = renamed = {**library.items["k1"], "eTag": "e2", "name": "renamed.pdf"}
        library.serve("k1", read_of(renamed, "/Keep"))
        api.on("GET", roles_on("k1"), REFUSED)
        for record in db.records.values():
            record.org_id = db.org_id

        await run_reindex(lapsed, db, "status", ["k1"])

        assert db.records["k1"].record_name == "renamed.pdf"

    @pytest.mark.parametrize("why", ["no limit", "no licence", "the list of sites is unread"])
    async def test_otherwise_what_cannot_be_read_keeps_what_it_had(self, lapsed, api, db, checkpoints, monkeypatch, why) -> None:
        close_ops(api)
        if why == "no limit":
            db.access_limit = None
        elif why == "no licence":
            monkeypatch.setattr(db, "skips_permission_writes", AsyncMock(return_value=True))
        else:
            api.on("GET", "/v1.0/sites", REFUSED)

        gone = await run_full_sync(lapsed, db, checkpoints)

        assert not [node for node in gone if not node.startswith(USER_GROUPS)], "without a licence no group is read"
        assert why == "no licence" or self.may_open(db, OPS_ID) == {"bo@contoso.com"}, "nor any access"
        assert lapsed.full_sync_coverage().complete is (why != "the list of sites is unread")
        await notices_delivered(lapsed)
        (notice,) = sent(lapsed, "could not read everything")
        assert "left as they were" in notice["message"]
