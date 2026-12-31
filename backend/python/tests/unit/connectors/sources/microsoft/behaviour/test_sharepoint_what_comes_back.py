"""SharePoint Online without a folder filter: what was deleted and comes back is read, over the fake library of
``test_sharepoint_folder_filter_behaviour`` (Keep with keep.pdf; Excluded with x1.pdf and Sub, which holds y1.pdf; top.pdf)
and the two sites of ``test_sharepoint_online_sync_behaviour``.

- Delta names a folder that was moved, or restored, but not what is in it. A deleted folder takes what is stored under
  it along, so a folder moved out of it must be moved first, or read again.
- A library or a site that was deleted and restored has its old change link, which knows nothing of the time between.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest
from aiolimiter import AsyncLimiter
from ms_graph_fakes import graph_error, page
from sharepoint_behaviour_fakes import (
    DRIVE_ID,
    LIBRARY_REST,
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
    serve_library_permissions,
    serve_site_pages_permissions,
    site_payload,
    sp_user,
    user_grant,
)
from test_sharepoint_folder_filter_behaviour import (
    EXCLUDED,
    PAGES,
    SITE_REST,
    Library,
    file,
    folder,
    read_of,
    run_reindex,
    serve_site,
    set_filter,
    stored,
    sync,
    token,
)
from test_sharepoint_online_sync_behaviour import (
    ADMIN_FOLDER_ID,
    OPS_DRIVE,
    OPS_ID,
    OPS_ROOT,
    OPS_URL,
    delta_pages,
    ops_file,
    ops_root_item,
    serve_eng_and_ops,
)

from app.config.constants.arangodb import DeleteSource

if TYPE_CHECKING:
    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

OTHERS = {"k", "k1", "t1"}
SITE_ROLES = f"{SITE_REST}/roleassignments"


def gone(item_id: str, **facet: object) -> dict[str, Any]:
    return {"id": item_id, "deleted": {"state": "deleted"}, "parentReference": {"driveId": DRIVE_ID}, **facet}


def serve_pages(library: Library, link: str, *pages: list[dict[str, Any]]) -> str:
    """The changes after ``link``, each list on a page of its own. Returns the link they end with."""
    links = [link, *(f"next-{link}-{n}" for n in range(2, len(pages) + 1)), f"{link}-end"]
    for n, items in enumerate(pages):
        library.changes[links[n]] = (items, links[n + 1])
    return links[-1]


@pytest.fixture(autouse=True)
def no_pace(monkeypatch: pytest.MonkeyPatch) -> None:
    """The connector's own requests a second are not what these tests are about."""
    async def at_once(*_: object) -> None:
        return None

    monkeypatch.setattr("app.sources.client.resilience.ResiliencePolicy.acquire", at_once)
    monkeypatch.setattr(AsyncLimiter, "acquire", at_once)


@pytest.fixture
def api(cloud: Any, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    route_sharepoint_http(monkeypatch, cloud)
    serve_site(cloud)
    return cloud


@pytest.fixture
def library(api: Any) -> Library:  # noqa: ANN401
    return Library(api)


@pytest.fixture(params=["trash", "no-trash"])
async def synced(request: Any, api: Any, library: Library, db: Any, checkpoints: Any) -> SharePointConnector:  # noqa: ANN401
    connector = await ready_connector(api, db, checkpoints)
    if request.param == "trash":
        db.keep_trash()
    await sync(connector)
    return connector


def move_sub_to_the_top(library: Library, *, children: int = 1) -> dict[str, Any]:
    """Sub leaves Excluded, and Excluded is deleted at the source with what is left in it."""
    moved = folder("y", "Sub", children=children)
    library.items["y"] = moved
    library.serve("y", read_of(moved))
    for item_id in ("x", "x1"):
        del library.items[item_id]
        library.serve(item_id, graph_error(404, "itemNotFound"))
    return moved


class TestAFolderMovedOutOfADeletedOne:
    @pytest.mark.parametrize("deleted_first", [True, False])
    async def test_it_keeps_what_is_in_it_wherever_the_deletion_is_named(
        self, synced: SharePointConnector, library: Library, db: Any, checkpoints: Any, deleted_first: bool,  # noqa: ANN401
    ) -> None:
        moved = move_sub_to_the_top(library)
        kept = {name: db.records[name].id for name in ("y", "y1")}
        library.changes["d1"] = ([gone("x"), moved] if deleted_first else [moved, gone("x")], "d2")

        await sync(synced)

        assert stored(db) >= OTHERS | {"y", "y1"}
        assert not {"x", "x1"} & stored(db)
        assert {name: db.records[name].id for name in ("y", "y1")} == kept
        assert not set(kept.values()) & set(db.deleted), "never in the trash, so not indexed again"
        assert library.listings("y") == 0, "and nothing is asked for it"
        assert token(checkpoints) == "d2"

    async def test_it_comes_back_whole_when_a_later_page_names_it(
        self, synced: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        moved = move_sub_to_the_top(library)
        library.changes["d1"] = ([gone("x")], "next-p2")
        library.changes["next-p2"] = ([moved], "d2")

        await sync(synced)

        assert stored(db) >= OTHERS | {"y", "y1"}
        assert not {"x", "x1"} & stored(db)
        assert library.listings("y") == 1
        assert token(checkpoints) == "d2"

    async def test_an_edited_file_in_it_does_not_hide_the_others(
        self, synced: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Delta names the edited file, and the folder above it as the file's parent."""
        library.items["y2"] = file("y2", "y2.pdf", "y")
        library.changes["d1"] = ([library.items["y2"]], "d2")
        await sync(synced)
        moved = move_sub_to_the_top(library, children=2)
        library.items["y1"] = edited = file("y1", "y1.pdf", "y", etag="e2")
        library.changes["d2"] = ([gone("x")], "next-p2")
        library.changes["next-p2"] = ([edited, moved], "d3")

        await sync(synced)

        assert {"y", "y1", "y2"} <= stored(db)
        assert db.records["y1"].external_revision_id == "e2"
        assert token(checkpoints) == "d3"

    async def test_a_folder_stored_only_as_a_stand_in_is_read(
        self, synced: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """A file of it was written before it, so a placeholder stands for it."""
        library.changes["d1"] = ([gone("x")], "d2")
        await sync(synced)
        moved = move_sub_to_the_top(library, children=2)
        library.items["y2"] = file("y2", "y2.pdf", "y")
        db.records["y"] = db.records["k"].model_copy(update={
            "id": "rec-y", "external_record_id": "y", "record_name": "y", "is_placeholder": True,
            "external_revision_id": None,
        })
        (db.trash or {}).pop("y", None)
        library.changes["d2"] = ([library.items["y2"], moved], "d3")

        await sync(synced)

        assert {"y", "y1", "y2"} <= stored(db)
        assert token(checkpoints) == "d3"

    async def test_a_folder_stored_only_as_a_stand_in_waits_until_its_permissions_can_be_read(
        self, synced: SharePointConnector, api: Any, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """A file in it was written by the run before. The folder is new all the same, and waits as any new item does."""
        library.changes["d1"] = ([gone("x")], "d2")
        await sync(synced)
        moved = move_sub_to_the_top(library, children=0)
        stand_in = db.records["k"].model_copy(update={
            "id": "rec-y", "external_record_id": "y", "record_name": "y", "is_placeholder": True, "external_revision_id": None,
        })
        db.records["y"] = stand_in
        (db.trash or {}).pop("y", None)
        library.changes["d2"] = ([moved], "d3")
        api.on("GET", f"{LIBRARY_REST}/items", graph_error(403, "accessDenied"))

        with left_out(synced, "permissions in library"):
            await sync(synced)
        assert db.records["y"] is stand_in and token(checkpoints) == "d2"

        serve_library_permissions(api)
        await sync(synced)
        assert db.records["y"].is_placeholder is False and token(checkpoints) == "d3"

    async def test_a_part_of_sharepoint_that_cannot_be_read_does_not_cost_it_its_files(
        self, synced: SharePointConnector, api: Any, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """What comes back from the trash waits for the permissions of its site; what was never there need not."""
        library.changes["d1"] = ([gone("x"), move_sub_to_the_top(library)], "d2")
        api.on("GET", SITE_ROLES, graph_error(403, "accessDenied"))

        with left_out(synced, "permissions of site"):
            await sync(synced)

        assert {"y", "y1"} <= stored(db)

    async def test_a_folder_filter_applies_to_what_is_moved_out(
        self, synced: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        library.items["z"] = folder("z", "Out", "y")
        library.serve("z", read_of(library.items["z"], "/Sub"))
        library.items["z1"] = file("z1", "z1.pdf", "z")
        set_filter(synced, f"{DRIVE_ID}:z")
        await sync(synced, full=True)
        moved = move_sub_to_the_top(library, children=2)
        library.changes["d1"] = ([gone("x")], "next-p2")
        library.changes["next-p2"] = ([moved], "d2")

        await sync(synced)

        assert {"y", "y1"} <= stored(db)
        assert not {"z", "z1"} & stored(db)

    async def test_what_is_gone_is_not_brought_back(
        self, synced: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        moved = move_sub_to_the_top(library, children=0)
        del library.items["y1"]
        library.changes["d1"] = ([gone("x")], "next-p2")
        library.changes["next-p2"] = ([moved, gone("y1")], "d2")

        await sync(synced)

        assert stored(db) & {"x", "x1", "y", "y1"} == {"y"}
        assert token(checkpoints) == "d2"


ORDERS = [
    "changed | gone | moved", "changed gone | moved", "changed | moved | gone", "moved | changed | gone",
    "moved | gone | changed", "gone | changed | moved", "gone | moved | changed", "changed | gone moved",
]


class TestWhatEarlierPagesNamedInAFolderMovedOutOfADeletedOne:
    """Sub is taken out of Excluded, and Excluded is deleted. In the same hour y1.pdf in Sub was edited, Inner (with n1.pdf)
    was shared and y3.pdf, deleted an hour before, was restored: the change list names these too, in any order."""

    @pytest.fixture(params=["no-filter", "filter"])
    async def world(self, request: Any, synced: SharePointConnector, library: Library, db: Any) -> dict[str, list]:  # noqa: ANN401
        inner, quiet = folder("n", "Inner", "y"), folder("q", "Quiet")
        restored = file("y3", "y3.pdf", "y")
        library.items |= {"n": inner, "n1": file("n1", "n1.pdf", "n"), "y3": restored, "q": quiet, "q1": file("q1", "q1.pdf", "q")}
        library.serve("n", read_of(inner, "/Excluded/Sub"))
        library.serve("q", read_of(quiet))
        if request.param == "filter":
            set_filter(synced, f"{DRIVE_ID}:q")
        await sync(synced, full=True)
        library.changes["d1"] = ([gone("y3", file={})], "d2")
        await sync(synced)
        assert {"y", "y1", "n", "n1", "x", "x1"} <= stored(db) and "y3" not in stored(db)
        assert ("q" in stored(db)) is (request.param == "no-filter")
        library.items["y1"] = edited = file("y1", "y1.pdf", "y", etag="e2")
        library.items["n"] = shared = {**inner, "eTag": "e-n2"}
        library.serve("n", read_of(shared, "/Sub"))
        return {"changed": [edited, shared, restored], "gone": [gone("x")], "moved": [move_sub_to_the_top(library, children=3)]}

    @pytest.mark.parametrize("order", ORDERS)
    async def test_all_of_it_is_there(
        self, synced: SharePointConnector, library: Library, db: Any, checkpoints: Any, world: dict[str, list], order: str,  # noqa: ANN401
    ) -> None:
        end = serve_pages(library, "d2", *([item for what in one.split() for item in world[what]] for one in order.split(" | ")))

        await sync(synced)

        assert {"y", "y1", "y3", "n", "n1"} <= stored(db)
        assert db.records["y1"].external_revision_id == "e2"
        assert not {"x", "x1"} & stored(db)
        assert token(checkpoints) == end

    @pytest.mark.parametrize("facet", [{"folder": {}}, {"package": {"type": "oneNote"}}])
    async def test_whatever_a_deletion_that_is_not_a_files_says_it_was(
        self, synced: SharePointConnector, library: Library, db: Any, world: dict[str, list], facet: dict[str, Any],  # noqa: ANN401
    ) -> None:
        serve_pages(library, "d2", world["changed"], [gone("x", **facet)], world["moved"])

        await sync(synced)

        assert {"y", "y1", "y3", "n", "n1"} <= stored(db)

    async def test_a_folder_that_is_named_alive_and_gone_when_it_is_read(
        self, synced: SharePointConnector, library: Library, db: Any, world: dict[str, list],  # noqa: ANN401
    ) -> None:
        excluded = {**folder("x", "Excluded"), "eTag": guid_etag(ADMIN_FOLDER_ID)}
        serve_pages(library, "d2", world["changed"], [excluded], world["moved"])

        await sync(synced)

        assert {"y", "y1", "y3", "n", "n1"} <= stored(db)
        assert not {"x", "x1"} & stored(db)

    async def test_two_folders_are_tidied_up_in_one_hour(
        self, synced: SharePointConnector, library: Library, db: Any, checkpoints: Any, world: dict[str, list],  # noqa: ANN401
    ) -> None:
        """Papers was taken out of Keep, and Keep is deleted on yet another page."""
        library.items |= {"w": folder("w", "Papers", "k"), "w1": file("w1", "w1.pdf", "w")}
        library.serve("w", read_of(library.items["w"], "/Keep"))
        library.changes["d2"] = ([library.items["w"], library.items["w1"]], "d3")
        await sync(synced)
        assert {"w", "w1"} <= stored(db)
        library.items["w1"] = edited = file("w1", "w1.pdf", "w", etag="e2")
        library.items["w"] = moved = folder("w", "Papers")
        library.serve("w", read_of(moved))
        for item_id in ("k", "k1"):
            del library.items[item_id]
            library.serve(item_id, graph_error(404, "itemNotFound"))
        end = serve_pages(library, "d3", [*world["changed"], edited], world["gone"], world["moved"], [gone("k")], [moved])

        await sync(synced)

        assert {"y", "y1", "y3", "n", "n1", "w", "w1"} <= stored(db)
        assert not {"x", "x1", "k", "k1"} & stored(db)
        assert token(checkpoints) == end


class TestARestoredFolder:
    @staticmethod
    async def delete_keep(connector: SharePointConnector, library: Library, db: Any) -> None:  # noqa: ANN401
        library.changes["d1"] = ([gone("k")], "d2")
        await sync(connector)
        assert not {"k", "k1"} & stored(db)

    async def test_its_files_come_back_when_delta_names_only_the_folder(
        self, synced: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        await self.delete_keep(synced, library, db)
        library.changes["d2"] = ([library.items["k"]], "d3")

        await sync(synced)

        assert {"k", "k1"} <= stored(db)
        assert library.listings("k") == 1
        assert token(checkpoints) == "d3"

    async def test_nothing_more_is_asked_when_delta_names_its_files_too(
        self, synced: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        await self.delete_keep(synced, library, db)
        library.changes["d2"] = ([library.items["k1"], library.items["k"]], "d3")

        await sync(synced)

        assert {"k", "k1"} <= stored(db)
        assert library.listings("k") == 0

    async def test_a_tree_with_many_files_comes_back_whole(
        self, synced: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        library.children_page = 50
        many = {f"b{n}": file(f"b{n}", f"b{n}.pdf", "deep") for n in range(230)}
        library.items |= {"deep": folder("deep", "Deep", "k", children=230), **many}
        library.items["k"] = folder("k", "Keep", children=2)
        library.serve("deep", read_of(library.items["deep"], "/Keep"))
        library.changes["d1"] = ([library.items["k"], library.items["deep"], *many.values()], "d1b")
        await sync(synced)
        library.changes["d1b"] = ([gone("k")], "d2")
        await sync(synced)
        assert not {"k", "k1", "deep", *many} & stored(db)
        library.changes["d2"] = ([library.items["k"]], "d3")

        await sync(synced)

        assert {"k", "k1", "deep", *many} <= stored(db)
        assert (library.listings("k"), library.listings("deep")) == (1, 5)

    async def test_deleted_and_restored_within_the_hour_is_where_it_was_named_last(
        self, synced: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        kept = db.records["k1"].id
        library.changes["d1"] = ([gone("k"), library.items["k"]], "d2")
        await sync(synced)
        assert db.records["k1"].id == kept and kept not in db.deleted

        library.changes["d2"] = ([library.items["k"], gone("k")], "d3")
        await sync(synced)
        assert not {"k", "k1"} & stored(db)

    async def test_a_deleted_file_named_beside_it_does_not_stand_for_one_that_is_not_named(
        self, synced: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        await self.delete_keep(synced, library, db)
        deleted = {**gone("k0"), "parentReference": {"driveId": DRIVE_ID, "id": "k"}}
        library.changes["d2"] = ([library.items["k"], deleted], "d3")

        await sync(synced)

        assert {"k", "k1"} <= stored(db)

    @pytest.mark.parametrize("status", [403, 404])
    async def test_one_that_cannot_be_read_is_read_with_its_library_by_the_next_run(
        self, synced: SharePointConnector, api: Any, library: Library, db: Any, status: int,  # noqa: ANN401
    ) -> None:
        await self.delete_keep(synced, library, db)
        library.changes["d2"] = ([library.items["k"]], "d3")
        api.on("GET", Library.children_path("k"), graph_error(status, "refused"))

        with left_out(synced, "what is under folder k"):
            await sync(synced)
        await sync(synced)

        assert {"k", "k1"} <= stored(db)

    async def test_one_a_user_deleted_stays_away_and_is_not_read(
        self, api: Any, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        connector = await ready_connector(api, db, checkpoints)
        db.keep_trash()
        await sync(connector)
        for item_id in ("k", "k1"):
            db.trash[item_id] = db.records.pop(item_id).model_copy(
                update={"is_deleted": True, "delete_source": DeleteSource.USER}
            )
        library.changes["d1"] = ([folder("k", "Keep", children=2)], "d2")

        await sync(connector)

        assert not {"k", "k1"} & stored(db)
        assert library.listings("k") == 0

    @staticmethod
    def close_keep(api: Any, library: Library) -> None:  # noqa: ANN401
        """Keep has permissions of its own: only Ana may read it."""
        library.items["k"] = closed = {**library.items["k"], "sharepointIds": {"listItemUniqueId": ADMIN_FOLDER_ID}}
        library.serve("k", read_of(closed))
        serve_library_permissions(api, unique_items=((7, ADMIN_FOLDER_ID),))
        only_ana = role_assignment(sp_user(11, "ana@contoso.com"), "Read")
        api.on("GET", f"{LIBRARY_REST}/items(7)/roleassignments", rest_results(only_ana))
        api.on("GET", f"/v1.0/drives/{DRIVE_ID}/items/k/permissions", {"value": [user_grant("u1", "ana@contoso.com")]})

    @pytest.mark.parametrize("filtered", [False, True])
    @pytest.mark.parametrize("end", ["the site is refused", "the service stops"])
    async def test_a_closed_one_is_read_again_until_a_run_gets_to_its_end(
        self, synced: SharePointConnector, api: Any, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
        end: str, filtered: bool,
    ) -> None:
        """It does not inherit, so it is there at once, with what is added to it. What comes back in it inherits, and waits
        for a run that read the permissions of the site and got to the end of the library."""
        def stops(_: object) -> None:
            raise asyncio.CancelledError

        async def stops_before_it_is_written(*_: object) -> None:
            raise asyncio.CancelledError

        async def broken_run() -> None:
            with pytest.MonkeyPatch.context() as patched:
                if end == "the service stops":
                    patched.setattr(synced, "_may_return", stops_before_it_is_written)
                    api.on("GET", PAGES, stops)  # where nothing came from the trash
                with pytest.raises(asyncio.CancelledError) if end == "the service stops" else left_out(synced, "permissions of site"):
                    await sync(synced)
            assert db.records["k"].inherit_permissions is False
            assert ("k1" in stored(db)) is (db.trash is None), "held, unless it was never in the trash"

        if filtered:
            set_filter(synced, EXCLUDED)
            await sync(synced, full=True)
        self.close_keep(api, library)
        await self.delete_keep(synced, library, db)
        library.changes["d2"] = ([library.items["k"]], "d3")
        if end == "the site is refused":
            api.on("GET", SITE_ROLES, graph_error(403, "accessDenied"))
        await broken_run()

        library.items["k2"] = added = file("k2", "added.pdf", "k")
        library.items["k"] = {**library.items["k"], "folder": {"childCount": 2}}
        library.changes["d2"] = library.changes["d3"] = ([added, library.items["k"]], "d4")
        await broken_run()
        assert "k2" in stored(db)

        api.on("GET", SITE_ROLES, rest_results())
        api.on("GET", PAGES, page([]))
        await sync(synced)

        assert {"k", "k1", "k2"} <= stored(db)
        assert token(checkpoints) == "d4"

    async def test_a_closed_one_is_read_once_more_at_its_next_change_and_then_no_more(
        self, synced: SharePointConnector, api: Any, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        self.close_keep(api, library)
        await self.delete_keep(synced, library, db)
        library.changes["d2"] = ([library.items["k"]], "d3")
        await sync(synced)
        assert {"k", "k1"} <= stored(db)
        listings = [library.listings("k")]

        for change, after in (("d3", "d4"), ("d4", "d5")):
            library.changes[change] = ([{**library.items["k"], "name": f"Keep {after}", "eTag": f"e-{after}"}], after)
            await sync(synced)
            listings.append(library.listings("k"))

        assert listings == ([1, 1, 1] if db.trash is None else [1, 2, 2])
        assert db.records["k"].external_revision_id == "e-d5"
        assert token(checkpoints) == "d5"


    @pytest.mark.parametrize("mode", ["folder", "status"])
    async def test_a_reindex_of_a_closed_one_still_empty_does_not_take_it_for_whole(
        self, api: Any, library: Library, db: Any, checkpoints: Any, mode: str,  # noqa: ANN401
    ) -> None:
        """An admin sees the folder without its files and presses Reindex. Any other folder gets its new eTag."""
        connector = await ready_connector(api, db, checkpoints)
        db.keep_trash()
        await sync(connector)
        self.close_keep(api, library)
        await self.delete_keep(connector, library, db)
        library.changes["d2"] = ([library.items["k"]], "d3")
        api.on("GET", SITE_ROLES, graph_error(403, "accessDenied"))
        with left_out(connector, "permissions of site"):
            await sync(connector)
        assert "k" in stored(db) and "k1" not in stored(db)
        for record in db.records.values():
            record.org_id = db.org_id
        library.serve("x", read_of({**library.items["x"], "eTag": "e-x2"}))

        await run_reindex(connector, db, mode, ["k", "x"])
        assert db.records["x"].external_revision_id == "e-x2"
        api.on("GET", SITE_ROLES, rest_results())
        await sync(connector)

        assert {"k", "k1"} <= stored(db)
        assert token(checkpoints) == "d3"

    @pytest.mark.parametrize(("between", "listings"), [({"file": {}}, 1), ({}, 2)])
    async def test_named_again_it_is_read_again_only_after_a_page_that_deletes_a_folder(
        self, api: Any, library: Library, db: Any, checkpoints: Any, between: dict[str, Any], listings: int,  # noqa: ANN401
    ) -> None:
        connector = await ready_connector(api, db, checkpoints)
        db.keep_trash()
        await sync(connector)
        await self.delete_keep(connector, library, db)
        end = serve_pages(library, "d2", [library.items["k"]], [gone("t0", **between)], [library.items["k"]])

        await sync(connector)

        assert {"k", "k1"} <= stored(db)
        assert library.listings("k") == listings
        assert token(checkpoints) == end


def away(db: Any, *files: str) -> set[str]:  # noqa: ANN401
    """The files nobody can open: a folder above them is not there."""
    def reaches_the_top(external_id: str) -> bool:
        record = db.records.get(external_id)
        parent = getattr(record, "parent_external_record_id", None)
        return record is not None and (parent is None or ":root:" in parent or reaches_the_top(parent))

    return {external_id for external_id in files if not reaches_the_top(external_id)}


class TestFilesMovedIntoAFolderMadeInTheSameHour:
    """Three files everybody can open, of two folders and the top, are moved into the new folder U; the change list names U and
    them on three pages. So U is listed: it is written first, or they would hang under nothing for as long as that takes."""

    FILES = ("t1", "k1", "x1")

    @pytest.fixture
    def end(self, synced: SharePointConnector, library: Library) -> str:
        library.items["u"] = new = folder("u", "U", children=3)
        library.serve("u", read_of(new))
        for item_id in self.FILES:
            library.items[item_id] = file(item_id, library.items[item_id]["name"], "u")
        return serve_pages(library, "d1", [new, library.items["t1"]], [library.items["k1"]], [library.items["x1"]])

    @staticmethod
    def writes(db: Any, monkeypatch: pytest.MonkeyPatch, *, stop_before: int = 0) -> list[tuple[str, set[str]]]:  # noqa: ANN401
        """Each write of a record from here on: which records, and what is away after it. The service stops before one."""
        seen: list[tuple[str, set[str]]] = []
        for name in ("on_new_records", "on_record_metadata_update", "on_updated_record_permissions"):
            write = getattr(db, name)

            async def written(what: Any, *args: object, _write: Any = write, **kwargs: object) -> None:  # noqa: ANN401
                if len(seen) + 1 == stop_before:
                    raise asyncio.CancelledError
                await _write(what, *args, **kwargs)
                records = [record for record, _ in what] if isinstance(what, list) else [what]
                seen.append((" ".join(r.external_record_id for r in records), away(db, *TestFilesMovedIntoAFolderMadeInTheSameHour.FILES)))

            monkeypatch.setattr(db, name, written)
        return seen

    async def test_none_of_them_is_away_at_any_moment(
        self, synced: SharePointConnector, library: Library, db: Any, checkpoints: Any, end: str, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
    ) -> None:
        seen = self.writes(db, monkeypatch)

        await sync(synced)

        assert seen[0][0] == "u" and [left for _, left in seen if left] == []
        assert len(seen) == 11, "each of them is a stop in the next test"
        assert {db.records[f].parent_external_record_id for f in self.FILES} == {"u"}
        assert db.records["u"].external_revision_id == "e-u"
        assert token(checkpoints) == end
        await sync(synced)
        assert library.listings("u") == 1

    @pytest.mark.parametrize("write", range(1, 12))
    async def test_nor_when_the_service_stops_and_the_next_run_goes_on(
        self, synced: SharePointConnector, library: Library, db: Any, checkpoints: Any, end: str, write: int,  # noqa: ANN401
    ) -> None:
        with pytest.MonkeyPatch.context() as patched:
            seen = self.writes(db, patched, stop_before=write)
            with pytest.raises(asyncio.CancelledError):
                await sync(synced)
            assert len(seen) == write - 1
        assert away(db, *self.FILES) == set()

        await sync(synced)

        assert {db.records[f].parent_external_record_id for f in self.FILES} == {"u"}
        assert db.records["u"].external_revision_id == "e-u"
        assert token(checkpoints) == end

    async def test_the_folder_is_announced_once(self, synced: SharePointConnector, db: Any, end: str) -> None:  # noqa: ANN401
        """Only on_new_records sends a message for it; what a metadata update writes sends none."""
        before = len(db.record_batches), len(db.metadata_updates)

        await sync(synced)

        assert [r.external_record_id for batch in db.record_batches[before[0]:] for r in batch].count("u") == 1
        assert [r.external_revision_id for r in db.metadata_updates[before[1]:] if r.external_record_id == "u"] == ["e-u"]

    async def test_one_whose_permissions_cannot_be_read_is_not_written_first(
        self, synced: SharePointConnector, db: Any, checkpoints: Any, end: str, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
    ) -> None:
        """It is stored as a stand-in only, so it counts as new: it waits until its permissions can be read."""
        db.records["u"] = db.records["k"].model_copy(update={
            "id": "rec-u", "external_record_id": "u", "record_name": "u", "is_placeholder": True, "external_revision_id": None,
        })
        access = synced._drive_item_access

        async def unreadable_for_u(item: Any, *args: object, **kwargs: object) -> Any:  # noqa: ANN401
            return None if item.id == "u" else await access(item, *args, **kwargs)

        monkeypatch.setattr(synced, "_drive_item_access", unreadable_for_u)
        seen = self.writes(db, monkeypatch)

        with left_out(synced, "permissions in library"):
            await sync(synced)

        assert "u" not in [name for name, _ in seen] and db.records["u"].is_placeholder
        assert token(checkpoints) == "d1"

    async def test_under_a_folder_filter_it_is_written_last_as_before(
        self, synced: SharePointConnector, library: Library, db: Any, checkpoints: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
    ) -> None:
        library.items |= {"q": folder("q", "Quiet"), "q1": file("q1", "q1.pdf", "q")}
        library.serve("q", read_of(library.items["q"]))
        set_filter(synced, f"{DRIVE_ID}:q")
        await sync(synced, full=True)
        library.items["u"] = new = folder("u", "U", children=2)
        library.serve("u", read_of(new))
        library.items |= {name: file(name, f"{name}.pdf", "u") for name in ("u0", "u1")}
        end = serve_pages(library, "d1", [new, library.items["u0"]], [library.items["u1"]])
        seen = self.writes(db, monkeypatch)

        await sync(synced)

        names = [name for name, _ in seen]
        assert names[0] == "u0 u1" and names.count("u") == 1
        assert db.records["u"].external_revision_id == "e-u"
        assert token(checkpoints) == end


class TestTheOrderOfOnePage:
    async def test_a_file_uploaded_under_the_name_of_a_deleted_one_is_written_after_that_deletion(
        self, synced: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Both have the same web address, and a message that pasted it is joined to the record stored there."""
        again = file("t2", "top.pdf", "root")
        library.items["t2"] = again
        del library.items["t1"]
        library.serve("t1", graph_error(404, "itemNotFound"))
        library.changes["d1"] = ([{**gone("t1"), "file": {}}, again], "d2")
        write, there = db.on_new_records, []

        async def written(records: Any) -> None:  # noqa: ANN401
            there.append(stored(db))
            await write(records)

        db.on_new_records = written
        await sync(synced)

        assert len(there) == 1 and "t1" not in there[0]
        assert "t2" in stored(db) and "t1" not in stored(db)
        assert token(checkpoints) == "d2"


class TestWhatAFolderCosts:
    async def test_a_folder_that_was_only_changed_is_not_read(
        self, synced: SharePointConnector, library: Library, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        library.changes["d1"] = ([folder("k", "Renamed", children=1)], "d2")

        await sync(synced)

        assert library.listings("k") == 0
        assert token(checkpoints) == "d2"

    async def test_a_new_empty_folder_is_not_read(
        self, synced: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        library.items["e"] = new = folder("e", "Empty", children=0)
        library.serve("e", read_of(new))
        library.changes["d1"] = ([new], "d2")

        await sync(synced)

        assert "e" in stored(db)
        assert library.listings("e") == 0
        assert token(checkpoints) == "d2"

    async def test_a_new_folder_whose_files_follow_on_a_later_page_is_read_once(
        self, synced: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        library.items["u"] = new = folder("u", "Upload", children=2)
        library.serve("u", read_of(new))
        files = [file("u0", "u0.pdf", "u"), file("u1", "u1.pdf", "u")]
        library.items |= {item["id"]: item for item in files}
        library.changes["d1"] = ([new, files[0]], "next-p2")
        library.changes["next-p2"] = ([files[1]], "d2")

        await sync(synced)

        assert {"u", "u0", "u1"} <= stored(db)
        assert library.listings("u") == 1
        assert token(checkpoints) == "d2"

    async def test_a_file_in_a_new_folder_that_cannot_be_read_hides_neither_the_folder_nor_the_others(
        self, synced: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Its files stand on two pages, so it is listed. Left unwritten until all of it can be read, it would hide the rest."""
        library.items["u"] = new = folder("u", "Upload", children=3)
        library.serve("u", read_of(new))
        files = [file(f"u{n}", f"u{n}.pdf", "u") for n in range(3)]
        library.items |= {item["id"]: item for item in files}
        library.changes["d1"] = ([new, files[0]], "next-p2")
        library.changes["next-p2"] = (files[1:], "d2")
        access = synced._drive_item_access

        async def unreadable_for_u1(item: Any, *args: object, **kwargs: object) -> Any:  # noqa: ANN401
            return None if item.id == "u1" else await access(item, *args, **kwargs)

        synced._drive_item_access = unreadable_for_u1
        for run in (1, 2):
            with left_out(synced, "permissions in library"):
                await sync(synced)
            assert {"u", "u0", "u2"} <= stored(db)
            assert not db.records["u"].is_placeholder, "a stand-in gives nobody access"
            assert "u1" not in stored(db)
            assert library.listings("u") == run
            assert token(checkpoints) == "d1", "the next run reads the same page, not the whole library"

        synced._drive_item_access = access
        await sync(synced)

        assert {"u", "u0", "u1", "u2"} <= stored(db)
        assert db.records["u"].external_revision_id == "e-u"
        assert token(checkpoints) == "d2"

    async def test_a_first_listing_that_starts_over_after_a_stop_reads_no_folder(
        self, synced: SharePointConnector, api: Any, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """It names every item by itself."""
        first = [root_item(), *(library.items[i] for i in ("x", "t1"))]
        rest = [library.items[i] for i in ("y", "y1", "x1", "k", "k1")]
        answers = iter([page(first, next_link=delta_url("p2")), graph_error(403, "accessDenied")])
        checkpoints.sync_points = {key: value for key, value in checkpoints.sync_points.items() if DRIVE_ID not in key}
        db.records = {key: record for key, record in db.records.items() if key == f"{DRIVE_ID}:root:root-item"}
        api.on("GET", delta_path(), lambda _: api._render(next(answers), _))
        with left_out(synced, "changes of library"):
            await sync(synced)
        api.on("GET", delta_path(), page([*first, *rest], delta_link=delta_url("d1")))

        await sync(synced)

        assert OTHERS | {"x", "x1", "y", "y1"} <= stored(db)
        assert [library.listings(i) for i in ("x", "y", "k")] == [0, 0, 0]

    async def test_under_a_folder_filter_one_that_moved_into_it_before_the_listing_started_over_is_read(
        self, synced: SharePointConnector, api: Any, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Its files were named before the stop, and left out there: it was still in the excluded folder."""
        set_filter(synced, EXCLUDED)
        await sync(synced, full=True)
        assert stored(db) & {"x", "x1", "y", "y1"} == set()
        first = page([root_item(), *(library.items[i] for i in ("x", "x1", "y", "y1"))], next_link=delta_url("p2"))
        answers = iter([first, graph_error(403, "accessDenied")])
        checkpoints.sync_points = {key: value for key, value in checkpoints.sync_points.items() if DRIVE_ID not in key}
        api.on("GET", delta_path(), lambda request: api._render(next(answers), request))
        with left_out(synced, "changes of library"):
            await sync(synced)
        library.items["y"] = moved = folder("y", "Sub")
        library.serve("y", read_of(moved))
        whole = [root_item(), *(library.items[i] for i in ("x", "x1")), moved, *(library.items[i] for i in ("y1", "k", "k1", "t1"))]
        api.on("GET", delta_path(), page(whole, delta_link=delta_url("d1")))

        await sync(synced)

        assert {"y", "y1"} <= stored(db)
        assert not {"x", "x1"} & stored(db)
        assert token(checkpoints) == "d1"


class TestARestoredLibraryOrSite:
    @pytest.fixture(params=["trash", "no-trash"])
    async def both(self, request: Any, cloud: Any, db: Any, checkpoints: Any, monkeypatch: Any) -> SharePointConnector:  # noqa: ANN401
        route_sharepoint_http(monkeypatch, cloud)
        cloud.on("GET", drive_path(), page([drive_payload()]))
        cloud.on("GET", f"/v1.0/drives/{DRIVE_ID}/root", root_item())
        serve_library_permissions(cloud)
        serve_site_pages_permissions(cloud)
        connector = await ready_connector(cloud, db, checkpoints)
        serve_eng_and_ops(cloud)
        delta_pages(cloud, {None: page([root_item(), file_item("i1", "plan.docx")], delta_link=delta_url("d1")),
                            "d1": page([], delta_link=delta_url("d1"))})
        if request.param == "trash":
            db.keep_trash(keep_groups=True)
        await connector.run_sync()
        assert "o1" in db.records
        return connector

    @staticmethod
    def ops_changes(api: Any) -> None:  # noqa: ANN401
        """The Ops library: everything without a link; "nothing changed" for a link from before."""
        path = delta_path(OPS_DRIVE, OPS_ID)
        full = page([ops_root_item(), ops_file("o1", "budget.pdf")], delta_link=delta_url("ops2", OPS_DRIVE))
        same = page([], delta_link=delta_url("ops2", OPS_DRIVE))
        api.on("GET", path, lambda r: api._render(same if api.query(r).get("token") else full, r))

    async def test_a_restored_library_has_its_files_again(self, both: SharePointConnector, cloud: Any, db: Any) -> None:  # noqa: ANN401
        self.ops_changes(cloud)
        cloud.on("GET", drive_path(OPS_ID), page([]))
        cloud.on("GET", f"/v1.0/drives/{OPS_DRIVE}", graph_error(404, "itemNotFound"))
        await both.run_sync()
        assert "o1" not in db.records

        cloud.on("GET", drive_path(OPS_ID), page([drive_payload(OPS_DRIVE, "Ops Docs")]))
        serve_library_permissions(cloud, drive_id=OPS_DRIVE)
        await both.run_sync()

        assert {f"{OPS_DRIVE}:root:{OPS_ROOT}", "o1"} <= set(db.records)

    async def test_a_restored_site_has_its_files_again(self, both: SharePointConnector, cloud: Any, db: Any) -> None:  # noqa: ANN401
        self.ops_changes(cloud)
        cloud.on("GET", "/v1.0/sites", page([]))
        cloud.on("GET", f"/v1.0/sites/{OPS_ID}", graph_error(404, "itemNotFound"))
        await both.run_sync()
        assert "o1" not in db.records and OPS_ID not in both._discovered_site_ids

        ops = site_payload(OPS_ID, OPS_URL, "ops")
        cloud.on("GET", "/v1.0/sites", page([ops]))
        cloud.on("GET", f"/v1.0/sites/{OPS_ID}", ops)
        await both.run_sync()

        assert {f"{OPS_DRIVE}:root:{OPS_ROOT}", "o1"} <= set(db.records)

    async def test_the_other_library_goes_on_from_its_link(self, both: SharePointConnector, cloud: Any) -> None:  # noqa: ANN401
        self.ops_changes(cloud)
        cloud.on("GET", drive_path(OPS_ID), page([]))
        cloud.on("GET", f"/v1.0/drives/{OPS_DRIVE}", graph_error(404, "itemNotFound"))
        before = len(cloud.calls("GET", delta_path()))

        await both.run_sync()

        assert [cloud.query(r).get("token") for r in cloud.calls("GET", delta_path())[before:]] == ["d1"]
