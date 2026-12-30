"""SharePoint Online: the access of a single file changes at the source while a run is under way (it is closed to most
people, shared with one more, or follows its folder again), over the two sites of ``test_sharepoint_online_sync_behaviour``.

Graph's change list names such a file once, without saying whether it has permissions of its own. SharePoint's list of
the items that have them does, so it has to be read after the answer that names the file.
"""

from __future__ import annotations

import asyncio
import itertools
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from aiolimiter import AsyncLimiter
from ms_graph_fakes import graph_error, json_response, page
from sharepoint_behaviour_fakes import (
    DRIVE_ID,
    LIBRARY_REST,
    NO_DRAFTS,
    SITE_ID,
    SITE_PAGES_REST,
    SP_HOST,
    deleted_item,
    delta_path,
    delta_url,
    drive_path,
    drive_payload,
    file_item,
    guid_etag,
    left_out,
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
    sp_group,
    sp_user,
    unique_list_items,
)
from test_sharepoint_online_sync_behaviour import (
    ADMIN_FOLDER_ID,
    EEEU_CLAIM,
    INHERITING_ID,
    OPS_DRIVE,
    OPS_ID,
    OPS_REST,
    OPS_ROOT,
    OPS_URL,
    SECRET_PAGE_ID,
    SHARED_PDF_ID,
    SITE_REST,
    rest_users,
    serve_eng_and_ops,
    site_page,
    stored_link,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

ANA, BO = sp_user(11, "ana@contoso.com"), sp_user(12, "bo@contoso.com")
MEMBERS = sp_group(5, "Eng Members")
EVERYONE = {"Id": 2, "Title": "Everyone except external users", "LoginName": EEEU_CLAIM, "PrincipalType": 4}
# Item id in Graph: Id and UniqueId in SharePoint's list.
IN_THE_LIST = {"pay": (9, SHARED_PDF_ID), "plan": (7, ADMIN_FOLDER_ID), "new": (8, INHERITING_ID), "folder": (12, "cccccccc-0000-4000-8000-000000000012")}
ITEMS = f"{LIBRARY_REST}/items"
ALL = "all"
FOLDER_CHILDREN = f"/v1.0/drives/{DRIVE_ID}/items/folder/children"
ROOT = f"{DRIVE_ID}:root:{root_item()['id']}"
UNKNOWN = graph_error(400, "-2147024809, System.ArgumentException", "Value does not fall within the expected range.")
NOT_THERE = graph_error(404, "-2130575338, Microsoft.SharePoint.SPException", "Item does not exist. It may have been deleted by another user.")


@pytest.fixture(autouse=True)
def no_pace(monkeypatch: pytest.MonkeyPatch) -> None:
    """The connector's own requests a second are not what these tests are about."""
    async def at_once(*_: object) -> None:
        return None

    monkeypatch.setattr("app.sources.client.resilience.ResiliencePolicy.acquire", at_once)
    monkeypatch.setattr(AsyncLimiter, "acquire", at_once)


@pytest.fixture
def api(cloud: Any, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    """The library holds pay.pdf and plan.pdf, and both take the access of the site."""
    route_sharepoint_http(monkeypatch, cloud)
    cloud.on("GET", drive_path(), page([drive_payload()]))
    cloud.on("GET", f"/v1.0/drives/{DRIVE_ID}/root", root_item())
    serve_site_pages_permissions(cloud)
    serve_eng_and_ops(cloud)
    cloud.on("GET", delta_path(OPS_DRIVE), page([], delta_link=delta_url("o1", OPS_DRIVE)))
    have_their_own(cloud)
    cloud.on("GET", f"/v1.0/drives/{OPS_DRIVE}", {"id": OPS_DRIVE, "sharePointIds": {"listId": "ops-list", "siteUrl": OPS_URL}})
    cloud.on("GET", f"{OPS_REST}/lists(guid'ops-list')", rest_body({"HasUniqueRoleAssignments": False, **NO_DRAFTS}))
    cloud.on("GET", f"{OPS_REST}/lists(guid'ops-list')/items", rest_results())
    for item in IN_THE_LIST:
        serve_item(cloud, item, [])
    answers(cloud, {ALL: [root_item(), pdf("pay"), pdf("plan")], "d1": []})
    return cloud


@pytest.fixture
async def connector(api: Any, db: Any, checkpoints: Any) -> SharePointConnector:  # noqa: ANN401
    return await ready_connector(api, db, checkpoints)


def pdf(name: str, version: int = 1) -> dict[str, Any]:
    return file_item(name, f"{name}.pdf", etag=guid_etag(IN_THE_LIST[name][1], version))


def folder(children: int = 0) -> dict[str, Any]:
    return {**file_item("folder", "Staff", etag=guid_etag(IN_THE_LIST["folder"][1])), "file": None, "folder": {"childCount": children}}


def in_folder(name: str) -> dict[str, Any]:
    return file_item(name, f"{name}.pdf", etag=guid_etag(IN_THE_LIST[name][1]), parent_id="folder", path="/drive/root:/Staff")


def have_their_own(api: Any, *, without: tuple[str, ...] = (), **grants: tuple[dict[str, Any], ...]) -> None:  # noqa: ANN401
    """These items have permissions of their own from now on, and no others. ``without``: what the library's list does not show."""
    serve_library_permissions(api, unique_items=tuple(IN_THE_LIST[item] for item in grants),
                              other_items=tuple(entry for item, entry in IN_THE_LIST.items() if item not in {*grants, *without}))
    for item, principals in grants.items():
        api.on("GET", f"{ITEMS}({IN_THE_LIST[item][0]})/roleassignments", rest_results(*(role_assignment(p, "Read") for p in principals)))


def by_itself(api: Any, item: str, answer: Any) -> None:  # noqa: ANN401
    """What SharePoint says when it is asked for this one item: whether it has permissions of its own, or the whole answer."""
    number, unique_id = IN_THE_LIST[item]
    said = rest_body({"Id": number, "HasUniqueRoleAssignments": answer}) if isinstance(answer, bool) else answer
    api.on("GET", f"{LIBRARY_REST}/GetItemByUniqueId(guid'{unique_id}')", said)


def vanishes(api: Any, item: str) -> None:  # noqa: ANN401
    """It is deleted, or moved to another library: neither of the two knows it."""
    have_their_own(api, without=(item,))
    by_itself(api, item, UNKNOWN)
    api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/{item}", graph_error(404, "itemNotFound"))


def answers(api: Any, pages: dict[str, Any]) -> None:  # noqa: ANN401
    """The change list by the place it is asked from. An answer is what it names, or a function that changes the source first and returns that.
    ALL is the beginning, whose saved place is d1; that of d1 is d2, from where nothing is new. ``d1.2`` is the second page of ``d1``."""
    def handler(request: Any) -> Any:  # noqa: ANN401
        place = api.query(request).get("token", ALL)
        named = pages.get(place, [])
        named = named() if callable(named) else named
        begun, _, number = place.partition(".")
        following = f"{begun}.{int(number or 1) + 1}"
        if following in pages:
            return json_response(page(named, next_link=delta_url(following)))
        return json_response(page(named, delta_link=delta_url({ALL: "d1", "d1": "d2"}.get(begun, begun))))

    api.on("GET", delta_path(), handler)


def meanwhile(change: Callable[[], None], *named: dict[str, Any]) -> Callable[[], list[dict[str, Any]]]:
    """An answer that names these items, given right after the source has changed."""
    def answer() -> list[dict[str, Any]]:
        change()
        return list(named)

    return answer


def access(db: Any, item: str) -> set[str] | str:  # noqa: ANN401
    if db.inherit_edges[item]:
        assert db.record_permissions[item] == []
        return "its folder's"
    return {p.email or p.external_id.rpartition("-")[2] for p in db.record_permissions[item]}


def in_library(db: Any) -> set[str]:  # noqa: ANN401
    return {item for item, record in db.records.items() if record.external_record_group_id == DRIVE_ID}


class TestJustBeforeTheChangesAreAskedFor:
    @pytest.mark.parametrize(("before", "after", "expected"), [
        ({}, {"pay": (ANA,)}, {"ana@contoso.com"}),
        ({}, {"pay": (MEMBERS, BO)}, {"5", "bo@contoso.com"}),
        ({"pay": (ANA,)}, {}, "its folder's"),
    ], ids=["closed", "shared with one more", "open as its folder again"])
    async def test_the_file_has_its_new_access_after_that_run(self, connector, api, db, before, after, expected) -> None:
        have_their_own(api, **before)
        await connector.run_sync()
        answers(api, {"d1": meanwhile(lambda: have_their_own(api, **after), pdf("pay"))})

        await connector.run_sync()
        await connector.run_sync()

        assert access(db, "pay") == expected
        assert access(db, "plan") == "its folder's"

    async def test_a_closed_file_moved_here_from_another_library_stays_closed(self, connector, api, db) -> None:
        """new.pdf is ana's alone and lies in Ops, whose changes do not name the move yet. A moved file keeps its id and its permissions."""
        in_ops, (number, _) = f"{OPS_REST}/lists(guid'ops-list')/items", IN_THE_LIST["new"]
        have_their_own(api, without=("new",))
        api.on("GET", in_ops, unique_list_items(IN_THE_LIST["new"]))
        api.on("GET", f"{in_ops}({number})/roleassignments", rest_results(role_assignment(ANA, "Read")))
        serve_item(api, "new", [], drive_id=OPS_DRIVE)
        there = {**pdf("new"), "parentReference": {"driveId": OPS_DRIVE, "id": OPS_ROOT, "path": "/drive/root:"}}
        api.on("GET", delta_path(OPS_DRIVE, OPS_ID), page([there], delta_link=delta_url("o1", OPS_DRIVE)))
        await connector.run_sync()
        assert access(db, "new") == {"ana@contoso.com"} and "new" not in in_library(db)
        answers(api, {"d1": meanwhile(lambda: have_their_own(api, new=(ANA,)), pdf("new"))})

        await connector.run_sync()

        assert "new" in in_library(db) and access(db, "new") == {"ana@contoso.com"}

    @pytest.mark.parametrize("item", ["pay", "folder"])
    async def test_what_is_opened_again_follows_its_library_when_that_is_closed(self, connector, api, db, item) -> None:
        """SharePoint answers with the library's own permissions for an item that has none. A copy of them is right that hour and wrong ever after."""
        named = pdf("pay") if item == "pay" else folder()
        have_their_own(api, **{item: (ANA,)})
        answers(api, {ALL: [root_item(), named, pdf("plan")]})
        await connector.run_sync()
        assert access(db, item) == {"ana@contoso.com"}

        def opened() -> None:
            have_their_own(api)
            api.on("GET", f"{ITEMS}({IN_THE_LIST[item][0]})/roleassignments", rest_results(role_assignment(MEMBERS, "Read")))

        answers(api, {"d1": meanwhile(opened, named)})
        await connector.run_sync()
        assert access(db, item) == "its folder's"

        serve_library_permissions(api, unique=True, role_assignments=(role_assignment(ANA, "Read"),))
        await connector.run_sync()
        assert access(db, item) == "its folder's"
        assert not db.record_groups[DRIVE_ID].inherit_permissions
        assert [p.email for p in db.record_group_permissions[DRIVE_ID]] == ["ana@contoso.com"]

    async def test_whoever_was_sent_a_link_can_open_the_file(self, connector, api, db) -> None:
        """A link is a group of its own on the file, made after the run had listed the site's groups."""
        await connector.run_sync()
        api.on("GET", f"{SITE_REST}/sitegroups/GetById(31)/users", rest_users(BO))
        link = sp_group(31, "SharingLinks.0f6e.OrganizationView.9a1b")
        answers(api, {"d1": meanwhile(lambda: have_their_own(api, pay=(MEMBERS, link)), pdf("pay"))})

        await connector.run_sync()

        assert access(db, "pay") == {"5", "31"}
        assert db.user_groups[f"{SITE_ID}-31"] == ["bo@contoso.com"]

    async def test_a_folder_made_closed_and_filled(self, connector, api, db) -> None:
        await connector.run_sync()
        api.on("GET", FOLDER_CHILDREN, page([in_folder("new")]))
        answers(api, {"d1": meanwhile(lambda: have_their_own(api, folder=(ANA,)), folder(children=1), in_folder("new"))})

        await connector.run_sync()

        assert access(db, "folder") == {"ana@contoso.com"}
        assert (access(db, "new"), db.records["new"].parent_external_record_id) == ("its folder's", "folder")

    @pytest.mark.parametrize("trash", [True, False], ids=["with our trash", "without"])
    async def test_a_closed_folder_that_is_restored(self, connector, api, db, trash) -> None:
        """In the recycle bin it is in no list. The changes name the folder alone, so what is in it is listed."""
        if trash:
            db.keep_trash()
        api.on("GET", FOLDER_CHILDREN, page([in_folder("new")]))
        have_their_own(api, folder=(ANA,))
        answers(api, {ALL: [root_item(), folder(children=1), in_folder("new")]})
        await connector.run_sync()
        have_their_own(api)
        answers(api, {"d1": [{**deleted_item("folder"), "file": None, "folder": {}}, deleted_item("new")]})
        await connector.run_sync()
        assert not {"folder", "new"} & set(db.records)
        answers(api, {"d2": meanwhile(lambda: have_their_own(api, folder=(ANA,)), folder(children=1))})

        await connector.run_sync()

        assert access(db, "folder") == {"ana@contoso.com"}
        assert (access(db, "new"), db.records["new"].parent_external_record_id) == ("its folder's", "folder")

    async def test_a_file_that_is_edited_too_has_its_new_access(self, connector, api, db) -> None:
        await connector.run_sync()
        answers(api, {"d1": meanwhile(lambda: have_their_own(api, pay=(ANA,)), pdf("pay", 2))})

        await connector.run_sync()

        assert access(db, "pay") == {"ana@contoso.com"}

    async def test_a_new_file_is_not_open_to_the_whole_folder_first(self, connector, api, db) -> None:
        await connector.run_sync()
        answers(api, {"d1": meanwhile(lambda: have_their_own(api, new=(ANA,)), pdf("new"))})

        await connector.run_sync()

        assert access(db, "new") == {"ana@contoso.com"}


class TestWhileTheAnswersAreRead:
    async def test_a_file_named_by_the_second_page_of_the_changes(self, connector, api, db) -> None:
        """Microsoft does not say whether such a list ends where it stood at the first page: "the same item can show up anywhere in the
        @odata.nextLink sequence" (https://learn.microsoft.com/en-us/graph/delta-query-overview)."""
        await connector.run_sync()
        answers(api, {"d1": [pdf("plan", 2)], "d1.2": meanwhile(lambda: have_their_own(api, pay=(ANA,)), pdf("pay"))})

        await connector.run_sync()

        assert access(db, "pay") == {"ana@contoso.com"}

    async def test_a_file_named_after_a_list_that_was_cut(self, connector, api, db) -> None:
        """The service stopped between two pages. The next run goes on from the second one and then asks, on two pages, what changed since."""
        def stops() -> None:
            raise asyncio.CancelledError

        await connector.run_sync()
        answers(api, {"d1": [pdf("plan", 2)], "d1.2": meanwhile(stops)})
        with pytest.raises(asyncio.CancelledError):
            await connector.run_sync()
        answers(api, {"d1.2": [pdf("plan", 3)], "d2": meanwhile(lambda: have_their_own(api, pay=(ANA,)), pdf("pay")), "d2.2": [pdf("plan", 4)]})

        await connector.run_sync()

        assert access(db, "pay") == {"ana@contoso.com"}

    async def test_a_file_the_first_listing_names_twice(self, connector, api, db) -> None:
        """Closed after the first page has named it, and named again by the last one."""
        answers(api, {ALL: [root_item(), pdf("pay"), pdf("plan")], "all.2": meanwhile(lambda: have_their_own(api, pay=(ANA,)), pdf("pay"))})

        await connector.run_sync()

        assert access(db, "pay") == {"ana@contoso.com"}

    async def test_a_file_the_first_listing_has_named_is_right_an_hour_later(self, connector, api, db) -> None:
        answers(api, {ALL: [root_item(), pdf("pay")], "all.2": meanwhile(lambda: have_their_own(api, pay=(ANA,)), pdf("plan")), "d1": [pdf("pay")]})

        await connector.run_sync()
        assert access(db, "pay") == "its folder's"
        await connector.run_sync()

        assert access(db, "pay") == {"ana@contoso.com"}

    @pytest.mark.parametrize("closed", ["before the changes answer", "before the folder is listed"])
    async def test_a_file_in_a_new_folder(self, connector, api, db, closed) -> None:
        """The changes name the folder alone, so what is in it is listed. Closed before that listing, the file is named by the next run."""
        await connector.run_sync()

        def close() -> None:
            have_their_own(api, new=(ANA,))

        at_once = closed == "before the changes answer"
        answers(api, {"d1": meanwhile(close, folder(children=1)) if at_once else [folder(children=1)], "d2": [] if at_once else [in_folder("new")]})
        listing = meanwhile(lambda: None if at_once else close(), in_folder("new"))
        api.on("GET", FOLDER_CHILDREN, lambda _: json_response(page(listing())))

        await connector.run_sync()
        if not at_once:
            assert access(db, "new") == "its folder's"
            await connector.run_sync()

        assert access(db, "new") == {"ana@contoso.com"}

    @pytest.mark.parametrize("pages", [1, 2])
    async def test_a_file_closed_before_its_library_is_listed_once_more(self, connector, api, db, checkpoints, pages) -> None:
        """The team was made private, so its changes are read and then all of the library: the change falls between the two, and the link saved is
        that of the listing."""
        members = f"{SITE_REST}/sitegroups/GetById(5)/users"
        api.on("GET", members, rest_users(EVERYONE, ANA))
        await connector.run_sync()
        api.on("GET", members, rest_users(ANA))
        listing = {ALL: meanwhile(lambda: have_their_own(api, pay=(ANA,)), root_item(), pdf("pay"), *([pdf("plan", 2)] if pages == 1 else []))}
        answers(api, {"d1": [pdf("plan", 2)], **listing, **({"all.2": [pdf("plan", 2)]} if pages == 2 else {})})

        await connector.run_sync()

        assert stored_link(checkpoints)["deltaLink"] == delta_url("d1")
        assert access(db, "pay") == {"ana@contoso.com"}


class TestAReindexAtTheSameTime:
    """It works on the same connector and empties its caches, so two of them read the library at once, in any order."""

    CLOSED = SimpleNamespace(id="folder", e_tag=guid_etag(IN_THE_LIST["folder"][1]), sharepoint_ids=None)

    @pytest.fixture(autouse=True)
    async def a_closed_folder(self, connector, api) -> None:
        have_their_own(api, folder=(ANA,))
        answers(api, {ALL: [root_item(), pdf("pay"), folder()]})
        await connector.run_sync()

    @staticmethod
    async def in_this_order(connector: Any, monkeypatch: pytest.MonkeyPatch, order: tuple[str, ...], **readers: Any) -> dict[str, Any]:  # noqa: ANN401
        """Both start, and their requests to SharePoint for the library are answered in this order, one at a time."""
        ask, turns = connector._sharepoint_rest_pages, {name: asyncio.Semaphore(0) for name in readers}
        waits = {name: asyncio.Event() for name in readers}  # for its next turn, or it is through
        given, taken = [], []

        async def pages(url: str, **options: Any) -> Any:  # noqa: ANN401
            if (name := asyncio.current_task().get_name()) in turns and "/lists(" in url and "roleassignments" not in url:
                waits[name].set()
                await turns[name].acquire()
                taken.append(name)
            async for body in ask(url, **options):
                yield body

        monkeypatch.setattr(connector, "_sharepoint_rest_pages", pages)
        tasks = {name: asyncio.create_task(reader, name=name) for name, reader in readers.items()}
        for name, task in tasks.items():
            task.add_done_callback(lambda _, name=name: waits[name].set())
        for name in order:
            for waiting in waits.values():
                await asyncio.wait_for(waiting.wait(), 5)
            if not tasks[name].done():
                waits[name].clear()
                turns[name].release()
                given.append(name)
        for name in given[-1:]:
            await asyncio.wait_for(waits[name].wait(), 5)
        assert taken == given, "in the order asked for"
        for turn in turns.values():
            for _ in range(9):  # whoever has to ask again may
                turn.release()
        return {name: await asyncio.wait_for(task, 5) for name, task in tasks.items()}

    async def is_closed(self, connector: Any, *, sync: bool) -> bool | None:  # noqa: ANN401
        if sync:
            follows_the_site, _ = await connector._get_library_access(SITE_ID, SimpleNamespace(id=DRIVE_ID, share_point_ids=None))
            assert follows_the_site
        return await connector._drive_item_has_unique_permissions(self.CLOSED, DRIVE_ID)

    @pytest.mark.parametrize("order", sorted({*itertools.permutations(("sync", "sync", "reindex", "reindex"))}), ids="-".join)
    async def test_a_closed_folder_stays_closed_for_the_sync_and_the_reindex(self, connector, monkeypatch, order) -> None:
        connector._reset_permission_caches()

        both = await self.in_this_order(connector, monkeypatch, order, sync=self.is_closed(connector, sync=True), reindex=self.is_closed(connector, sync=False))

        assert both == {"sync": True, "reindex": True}
        assert await self.is_closed(connector, sync=False), "and for whoever asks next"

    @pytest.mark.parametrize("order", sorted({*itertools.permutations(("one", "one", "other", "other"))}), ids="-".join)
    async def test_it_stays_closed_for_two_reindexes_without_a_sync(self, connector, api, db, monkeypatch, order) -> None:
        stored = db.records["folder"]
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/folder", {**folder(), "parentReference": {**folder()["parentReference"], "siteId": SITE_ID}})

        await self.in_this_order(connector, monkeypatch, order, one=connector.reindex_records([stored]), other=connector.reindex_records([stored]))

        assert access(db, "folder") == {"ana@contoso.com"}
        assert await self.is_closed(connector, sync=False), "and for whoever asks next"

    async def test_what_a_reindex_asked_for_earlier_does_not_decide(self, connector, api, db, monkeypatch) -> None:
        """It has asked which items have permissions of their own, beside the sync's comparison. pay.pdf is closed, the changes name it, and only
        then does the reindex get its answer, before the sync asks again."""
        ask, look_up, asked, named = connector._sharepoint_rest_pages, db.get_record_by_external_id, asyncio.Event(), asyncio.Event()

        async def pages(url: str, **options: Any) -> Any:  # noqa: ANN401
            nonlocal reindex
            bodies = [body async for body in ask(url, **options)]
            if url.partition("?")[0] == f"https://{SP_HOST}{ITEMS}":
                if asyncio.current_task().get_name() == "reindex":
                    asked.set()
                    await named.wait()
                elif reindex is None:
                    reindex = asyncio.create_task(the_reindex(), name="reindex")
                    await asked.wait()
            for body in bodies:
                yield body

        async def looked_up(connector_id: str, item: str, **options: Any) -> Any:  # noqa: ANN401
            if item == "pay" and asked.is_set() and not named.is_set():
                named.set()
                await reindex
            return await look_up(connector_id, item, **options)

        async def the_reindex() -> bool | None:
            return await connector._drive_item_has_unique_permissions(SimpleNamespace(id="pay", e_tag=pdf("pay")["eTag"], sharepoint_ids=None), DRIVE_ID)

        reindex: Any = None
        monkeypatch.setattr(connector, "_sharepoint_rest_pages", pages)
        monkeypatch.setattr(db, "get_record_by_external_id", looked_up)
        answers(api, {"d1": meanwhile(lambda: have_their_own(api, folder=(ANA,), pay=(ANA,)), pdf("pay"))})

        await connector.run_sync()

        assert reindex.result() is False, "it was answered as things stood before"
        assert access(db, "pay") == {"ana@contoso.com"}


class TestAnItemTheListDoesNotShow:
    """A listing names it, and the list of the library's items, read after that or before, does not have it. That never says that it takes its
    folder's access: it is gone by now, or was made since, and each is asked for by itself."""

    @pytest.mark.parametrize("item", ["pay", "folder"])
    async def test_a_closed_one_that_vanishes_is_open_to_nobody(self, connector, api, db, checkpoints, item) -> None:
        """Bo was taken off it, so the changes name it. It goes in that run, with what is in it, not when the changes name its deletion. The run
        is no failure, and its link moves on."""
        named = pdf("pay", 2) if item == "pay" else folder()
        have_their_own(api, **{item: (ANA, BO)})
        answers(api, {ALL: [root_item(), named, in_folder("new")] if item == "folder" else [root_item(), named]})
        await connector.run_sync()
        assert access(db, item) == {"ana@contoso.com", "bo@contoso.com"}
        answers(api, {"d1": meanwhile(lambda: vanishes(api, item), named)})

        await connector.run_sync()

        assert in_library(db) == {ROOT}
        assert stored_link(checkpoints)["deltaLink"] == delta_url("d2")
        assert connector._health.complete

    @pytest.mark.parametrize("where", ["the changes", "a folder that came back"])
    async def test_one_moved_into_a_folder_that_is_deleted_is_gone(self, connector, api, db, where) -> None:
        """Also when the changes were to name the folder alone: that takes what is stored in it, and pay.pdf is still stored where it was."""
        in_changes = where == "the changes"
        answers(api, {ALL: [root_item(), pdf("pay"), *([folder()] if in_changes else [])]})
        await connector.run_sync()
        api.on("GET", FOLDER_CHILDREN, page([in_folder("pay")]))
        answers(api, {
            "d1": meanwhile(lambda: vanishes(api, "pay"), in_folder("pay") if in_changes else folder(children=1)),
            "d2": [{**deleted_item("folder"), "file": None, "folder": {}}],
        })

        await connector.run_sync()
        assert in_library(db) == {ROOT, "folder"}

        await connector.run_sync()
        assert in_library(db) == {ROOT}

    async def test_what_was_moved_out_of_a_folder_that_vanishes_keeps_its_record(self, connector, api, db) -> None:
        """Named after the folder on the same page. It is moved first, as when a folder is named as deleted."""
        answers(api, {ALL: [root_item(), folder(children=1), in_folder("new")]})
        await connector.run_sync()
        ids = {item: record.id for item, record in db.records.items()}
        answers(api, {"d1": meanwhile(lambda: vanishes(api, "folder"), folder(), pdf("new"))})

        await connector.run_sync()

        assert db.deleted == [ids["folder"]]
        assert (db.records["new"].id, db.records["new"].parent_external_record_id) == (ids["new"], ROOT)

    async def test_a_listing_takes_it_out_after_its_last_page(self, connector, api, db) -> None:
        """new.pdf was moved out of the folder and is named on the next page. It is moved, not taken out with the folder and stored anew."""
        answers(api, {ALL: [root_item(), folder(children=1), in_folder("new")]})
        await connector.run_sync()
        ids = {item: record.id for item, record in db.records.items()}
        await connector._forget_library(SITE_ID, DRIVE_ID)
        answers(api, {ALL: meanwhile(lambda: vanishes(api, "folder"), root_item(), folder()), "all.2": [pdf("new")]})

        await connector.run_sync()

        assert db.deleted == [ids["folder"]]
        assert (db.records["new"].id, db.records["new"].parent_external_record_id) == (ids["new"], ROOT)

    @pytest.mark.parametrize("again", ["on the same page", "on the next page", "in a folder on the next page"])
    async def test_one_that_is_there_again_stays(self, connector, api, db, again) -> None:
        """Deleted and restored within the run: what it is found as last decides."""
        def restored() -> None:
            have_their_own(api)
            by_itself(api, "pay", answer=False)
            serve_item(api, "pay", [])

        def gone_when_first_asked_for(_: object) -> Any:  # noqa: ANN401
            restored()
            return graph_error(404, "itemNotFound")

        await connector.run_sync()
        api.on("GET", FOLDER_CHILDREN, page([in_folder("pay"), in_folder("new")]))
        if again == "on the same page":  # read with the folder, and again as named
            vanishes(api, "pay")
            api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/pay", gone_when_first_asked_for)
            answers(api, {"d1": [folder(children=2), in_folder("pay")]})
        else:
            named = pdf("pay") if again == "on the next page" else folder(children=2)
            answers(api, {"d1": meanwhile(lambda: vanishes(api, "pay"), pdf("pay")), "d1.2": meanwhile(restored, named)})

        await connector.run_sync()

        assert "pay" in in_library(db) and access(db, "pay") == "its folder's"

    @pytest.mark.parametrize("moved", ["new", "folder"])
    async def test_one_that_is_stored_in_another_library_by_now_stays_there(self, connector, api, db, moved) -> None:
        """It keeps its id there, and the other library was read first. A file in a folder that moved may still be filed under this one."""
        answers(api, {ALL: [root_item(), folder(children=1), in_folder("new")]})
        await connector.run_sync()
        db.records[moved].external_record_group_id = OPS_DRIVE
        answers(api, {"d1": meanwhile(lambda: vanishes(api, "new"), in_folder("new"))})

        await connector.run_sync()

        assert {"new", "folder"} <= set(db.records)

    async def test_a_new_one_that_vanishes_is_not_stored(self, connector, api, db) -> None:
        await connector.run_sync()
        answers(api, {"d1": meanwhile(lambda: vanishes(api, "new"), pdf("new"))})

        await connector.run_sync()

        assert "new" not in db.records

    async def test_a_listing_of_the_library_takes_it_out_at_once(self, connector, api, db) -> None:
        """The listing named it, but it does not count as listed: Microsoft may never name its deletion. Here a team was made private."""
        members = f"{SITE_REST}/sitegroups/GetById(5)/users"
        api.on("GET", members, rest_users(EVERYONE, ANA))
        have_their_own(api, pay=(ANA,))
        await connector.run_sync()
        api.on("GET", members, rest_users(ANA))
        answers(api, {ALL: meanwhile(lambda: vanishes(api, "pay"), root_item(), pdf("pay"), pdf("plan"))})
        written = len(db.permission_updates)

        await connector.run_sync()

        assert "pay" not in db.records
        assert "pay" not in {record.external_record_id for record, _ in db.permission_updates[written:]}, "nor was it opened first"

    @pytest.mark.parametrize("where", ["the changes", "a listing of the library", "a folder that came back"])
    async def test_beside_one_that_is_refused_only_that_one_counts_as_unread(self, connector, api, db, where) -> None:
        """pay.pdf vanishes, and plan.pdf in the same library cannot be read: the run is no success for plan.pdf alone."""
        if where != "a folder that came back":
            have_their_own(api, pay=(ANA,), plan=(ANA,))
        if where != "a listing of the library":
            await connector.run_sync()

        def vanishes_and_refused() -> None:
            vanishes(api, "pay")
            have_their_own(api, without=("pay",), plan=(ANA,))
            api.on("GET", f"{ITEMS}({IN_THE_LIST['plan'][0]})/roleassignments", graph_error(403, "accessDenied"))

        api.on("GET", FOLDER_CHILDREN, page([in_folder("pay"), in_folder("plan")]))
        place, named = {"the changes": ("d1", [pdf("pay"), pdf("plan")]), "a listing of the library": (ALL, [root_item(), pdf("pay"), pdf("plan")]),
                        "a folder that came back": ("d1", [folder(children=2)])}[where]
        answers(api, {place: meanwhile(vanishes_and_refused, *named)})

        await connector.run_sync()

        assert connector._health.problems == [f"permissions in library {DRIVE_ID}: unreadable"]
        coverage = connector.full_sync_coverage()
        assert (coverage.complete, coverage.read_failed) == (True, True)

    @pytest.mark.parametrize(("own", "expected"), [(True, {"ana@contoso.com"}), (False, "its folder's")], ids=["closed", "open"])
    @pytest.mark.parametrize("where", ["a long listing", "a folder that came back"])
    async def test_one_made_since_the_list_was_read(self, connector, api, db, where, own, expected) -> None:
        def made() -> None:
            by_itself(api, "new", own)
            api.on("GET", f"{ITEMS}(8)/roleassignments", rest_results(role_assignment(ANA, "Read")))

        have_their_own(api, without=("new",))
        if where == "a long listing":
            answers(api, {ALL: [root_item(), pdf("pay")], "all.2": meanwhile(made, pdf("new")), "all.3": [pdf("plan")]})
        else:
            await connector.run_sync()
            children = meanwhile(made, in_folder("new"))
            api.on("GET", FOLDER_CHILDREN, lambda _: json_response(page(children())))
            answers(api, {"d1": [folder(children=1)]})

        await connector.run_sync()

        assert access(db, "new") == expected

    async def test_one_that_came_back_since_the_list_was_read(self, connector, api, db) -> None:
        have_their_own(api, pay=(ANA,))
        await connector.run_sync()
        by_itself(api, "pay", True)

        def lists_it_no_more() -> None:
            serve_library_permissions(api, other_items=(IN_THE_LIST["plan"],))

        answers(api, {"d1": meanwhile(lists_it_no_more, pdf("pay"))})

        await connector.run_sync()

        assert access(db, "pay") == {"ana@contoso.com"}

    async def test_one_that_is_listed_without_its_flag(self, connector, api, db) -> None:
        by_itself(api, "pay", True)
        have_their_own(api, pay=(ANA,))
        api.on("GET", ITEMS, rest_results({"Id": 9, "UniqueId": SHARED_PDF_ID}, {"Id": 7, "UniqueId": ADMIN_FOLDER_ID, "HasUniqueRoleAssignments": False}))

        await connector.run_sync()

        assert (access(db, "pay"), access(db, "plan")) == ({"ana@contoso.com"}, "its folder's")

    @pytest.mark.parametrize("answer", [UNKNOWN, NOT_THERE], ids=["400", "404"])
    async def test_one_that_sharepoint_never_lists_counts_as_before(self, connector, api, db, answer) -> None:
        """It is there, and SharePoint does not know it, as perhaps a file that was never checked in. No run fails for it."""
        have_their_own(api, without=("pay",))
        by_itself(api, "pay", answer)

        for version in range(1, 5):
            answers(api, {ALL: [root_item(), pdf("pay", version)], "d1": [pdf("pay", version)], "d2": [pdf("pay", version)]})
            await connector.run_sync()

            assert (access(db, "pay"), db.records["pay"].external_revision_id) == ("its folder's", pdf("pay", version)["eTag"])

    @pytest.mark.parametrize(("sharepoint", "graph"), [
        (graph_error(403, "accessDenied"), None), (rest_body({}), None), (rest_body({"Id": 9}), None),
        (rest_body({"Id": 9, "HasUniqueRoleAssignments": "false"}), None), (UNKNOWN, graph_error(403, "accessDenied")),
    ], ids=["refused", "empty", "no flag", "no plain flag", "unknown, and Graph refuses"])
    async def test_when_it_cannot_be_told_the_file_keeps_what_it_had(self, connector, api, db, checkpoints, sharepoint, graph) -> None:
        """Of SharePoint's answers only a plain yes or no counts. Without Graph's, "SharePoint does not know it" says nothing."""
        have_their_own(api, pay=(ANA,))
        await connector.run_sync()
        have_their_own(api, without=("pay",))
        by_itself(api, "pay", sharepoint)
        if graph:
            api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/pay", graph)
        answers(api, {"d1": [pdf("pay")]})

        with left_out(connector, "permissions in library"):
            await connector.run_sync()
        assert access(db, "pay") == {"ana@contoso.com"}
        assert stored_link(checkpoints)["deltaLink"] == delta_url("d1"), "asked for once more"

        have_their_own(api, pay=(ANA, BO))
        await connector.run_sync()
        assert access(db, "pay") == {"ana@contoso.com", "bo@contoso.com"}

    async def test_a_reindex_of_one_that_vanishes_opens_it_to_nobody(self, connector, api, db) -> None:
        """The reindex reads the file, which was edited, and asks for the list after that."""
        have_their_own(api, pay=(ANA,))
        await connector.run_sync()
        vanishes(api, "pay")
        edited = pdf("pay", 2)
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/pay", [{**edited, "parentReference": {**edited["parentReference"], "siteId": SITE_ID}}, graph_error(404, "itemNotFound")])

        await connector.reindex_records([db.records["pay"]])

        assert access(db, "pay") == {"ana@contoso.com"}


class TestAPageItsLibraryDoesNotShow:
    """The pages are listed first and their library's list is read after that, in every run."""

    PAGES, PAGE = f"/v1.0/sites/{SITE_ID}/pages", f"/v1.0/sites/{SITE_ID}/pages/{SECRET_PAGE_ID}"
    ASKED = f"{SITE_PAGES_REST}/GetItemByUniqueId(guid'{SECRET_PAGE_ID}')"

    @pytest.fixture(autouse=True)
    async def a_closed_page(self, connector, api, db) -> None:
        api.on("GET", self.PAGES, page([site_page(SECRET_PAGE_ID, "Reorg")]))
        serve_site_pages_permissions(api, unique_items=((4, SECRET_PAGE_ID),), role_assignments_by_item={4: (role_assignment(ANA, "Read"),)})
        await connector.run_sync()
        assert access(db, SECRET_PAGE_ID) == {"ana@contoso.com"}
        serve_page_library(api)

    async def test_one_that_vanishes_is_taken_out_and_never_opened(self, connector, api, db) -> None:
        api.on("GET", self.PAGE, graph_error(404, "itemNotFound"))
        written = len(db.permission_updates)

        await connector.run_sync()

        assert SECRET_PAGE_ID not in db.records
        assert len(db.permission_updates) == written

    @pytest.mark.parametrize(("closed", "expected"), [(False, "its folder's"), (True, {"bo@contoso.com"})], ids=["the site's", "its own"])
    async def test_one_that_sharepoint_never_lists_has_what_its_library_has(self, connector, api, db, closed, expected) -> None:
        serve_page_library(api, unique=closed, grants={None: (role_assignment(BO, "Read"),)})
        api.on("GET", self.PAGE, site_page(SECRET_PAGE_ID, "Reorg"))
        api.on("GET", self.ASKED, UNKNOWN)

        await connector.run_sync()

        assert access(db, SECRET_PAGE_ID) == expected

    async def test_when_it_cannot_be_told_the_page_keeps_what_it_had(self, connector, api, db) -> None:
        api.on("GET", self.PAGE, site_page(SECRET_PAGE_ID, "Reorg"))
        api.on("GET", self.ASKED, graph_error(403, "accessDenied"))

        with left_out(connector, "permissions of page Reorg"):
            await connector.run_sync()

        assert access(db, SECRET_PAGE_ID) == {"ana@contoso.com"}
        assert connector._health.error_class == "forbidden", "the run names SharePoint's refusal"

    async def test_a_reindex_of_one_that_vanishes_opens_it_to_nobody(self, connector, api, db) -> None:
        api.on("GET", self.PAGE, [site_page(SECRET_PAGE_ID, "Reorg", etag="pe2"), graph_error(404, "itemNotFound")])

        await connector.reindex_records([db.records[SECRET_PAGE_ID]])

        assert access(db, SECRET_PAGE_ID) == {"ana@contoso.com"}


class TestTheListCannotBeRead:
    @pytest.mark.parametrize("had", [{}, {"pay": (ANA,)}], ids=["its folder's access", "its own"])
    async def test_the_file_keeps_what_it_had_until_it_can(self, connector, api, db, checkpoints, had) -> None:
        have_their_own(api, **had)
        await connector.run_sync()
        kept = access(db, "pay")
        have_their_own(api, pay=(ANA, BO))
        api.on("GET", ITEMS, graph_error(403, "accessDenied"))
        answers(api, {"d1": [pdf("pay")]})

        with left_out(connector, "permissions in library"):
            await connector.run_sync()
        assert access(db, "pay") == kept
        assert stored_link(checkpoints)["deltaLink"] == delta_url("d1"), "asked for once more"

        have_their_own(api, pay=(ANA, BO))
        await connector.run_sync()
        assert access(db, "pay") == {"ana@contoso.com", "bo@contoso.com"}

    async def test_an_hour_without_changes_does_not_need_it(self, connector, api, db) -> None:
        await connector.run_sync()
        api.on("GET", ITEMS, graph_error(403, "accessDenied"))

        await connector.run_sync()

        assert access(db, "pay") == "its folder's"

    async def test_it_was_read_for_the_first_page_and_not_for_the_second(self, connector, api, db, checkpoints) -> None:
        await connector.run_sync()

        def refused() -> None:
            api.on("GET", ITEMS, graph_error(403, "accessDenied"))

        have_their_own(api, plan=(ANA,))
        answers(api, {"d1": [pdf("plan")], "d1.2": meanwhile(refused, pdf("pay"))})

        with left_out(connector, "permissions in library"):
            await connector.run_sync()
        assert access(db, "plan") == {"ana@contoso.com"}
        assert access(db, "pay") == "its folder's"
        assert stored_link(checkpoints)["deltaLink"] == delta_url("d1"), "both pages are asked for once more"

        have_their_own(api, plan=(ANA,), pay=(ANA,))
        answers(api, {"d1": [pdf("plan")], "d1.2": [pdf("pay")]})
        await connector.run_sync()
        assert access(db, "pay") == {"ana@contoso.com"}


class TestWhatItCosts:
    @staticmethod
    def reads(api: Any) -> dict[str, int]:  # noqa: ANN401
        """Reads for the permissions of Eng's library: which list it is, whether that has its own, the items that do, a page of 1,000 at a time,
        and who holds roles on those, a hundred at a time. No item is ever asked for by itself here."""
        assert not [r for r in api.requests if "GetItemByUniqueId" in str(r.url) or f"{ITEMS}(" in r.url.path or "/items/" in r.url.path]
        asked = api.calls("GET", ITEMS)
        assert all(api.query(call)["$top"] == ("100" if "$filter" in api.query(call) else "1000") for call in asked)
        return {what: len(api.calls("GET", path)) for what, path in {"id": f"/v1.0/drives/{DRIVE_ID}", "library": LIBRARY_REST}.items()} | {
            "items": len([call for call in asked if "$filter" not in api.query(call)]),
            "holders": len([call for call in asked if "$filter" in api.query(call)])}

    async def test_the_items_of_a_library_are_forgotten_when_it_is_through(self, connector, api) -> None:
        """A library can hold a million of them, and a company thousands of libraries."""
        await connector.run_sync()

        assert len(api.calls("GET", ITEMS)) == 2, "to compare who holds roles, and for the listing"
        assert connector._library_scopes == {}

    @pytest.mark.parametrize(("pages", "own", "holders"), [(1, 0, 0), (1, 1, 1), (1, 100, 1), (1, 101, 2), (3, 0, 0), (3, 250, 3)])
    async def test_an_hour_without_changes_reads_the_items_once_to_compare_who_holds_roles(self, connector, api, pages, own, holders) -> None:
        """No change list names somebody who was taken off above. A page holds 1,000 items: it tells which have permissions of their own."""
        def listed(request: Any) -> Any:  # noqa: ANN401
            query = api.query(request)
            if "$filter" in query:
                numbers = [int(condition.removeprefix("Id eq ")) for condition in query["$filter"].split(" or ")]
                return json_response(rest_results(*[{"Id": number, "RoleAssignments": {"results": []}} for number in numbers]))
            number = int(query.get("$skiptoken", 1))
            following = f"https://{SP_HOST}{ITEMS}?$top=1000&$skiptoken={number + 1}" if number < pages else None
            entries = [{"Id": n, "UniqueId": f"a1b2c3d4-0000-4000-8000-{n:012d}", "HasUniqueRoleAssignments": True} for n in range(1, own + 1)]
            others = [{"Id": n, "UniqueId": unique_id, "HasUniqueRoleAssignments": False} for n, unique_id in IN_THE_LIST.values()]
            return json_response(rest_results(*(entries if number == pages else others), *(others if pages == 1 else ()), next_url=following))

        api.on("GET", ITEMS, listed)
        await connector.run_sync()
        api.requests.clear()

        await connector.run_sync()

        assert self.reads(api) == {"id": 1, "library": 1, "items": pages, "holders": holders}

    async def test_an_hour_with_changes_reads_the_items_once_more(self, connector, api) -> None:
        await connector.run_sync()
        api.requests.clear()
        answers(api, {"d1": [pdf("pay", 2), pdf("plan", 2)]})

        await connector.run_sync()

        assert self.reads(api) == {"id": 1, "library": 1, "items": 2, "holders": 0}

    async def test_changes_on_many_pages_read_them_for_the_first_and_the_last(self, connector, api) -> None:
        """A new folder's files are listed with it, and the changes name them again on the pages after it."""
        await connector.run_sync()
        api.requests.clear()
        files = [file_item(f"f{n}", f"{n}.pdf", etag=f"e{n}", parent_id="folder", path="/drive/root:/Staff") for n in range(4)]
        api.on("GET", FOLDER_CHILDREN, page(files))
        answers(api, {"d1": [folder(children=4)], "d1.2": files[:1], "d1.3": files[1:2], "d1.4": files[2:3], "d1.5": files[3:]})

        await connector.run_sync()

        assert len(api.calls("GET", FOLDER_CHILDREN)) == 1
        api.requests = [r for r in api.requests if r.url.path != FOLDER_CHILDREN]
        assert self.reads(api) == {"id": 1, "library": 1, "items": 3, "holders": 0}

    async def test_a_listing_of_many_pages_does_the_same(self, connector, api) -> None:
        answers(api, {ALL: [root_item(), pdf("pay")], "all.2": [pdf("plan")], "all.3": [pdf("new")]})

        await connector.run_sync()

        assert self.reads(api) == {"id": 1, "library": 1, "items": 3, "holders": 0}
