"""SharePoint folder filter: a removal cut short, delta pages in any order, and what a full relist costs.

World: root / Keep (k: k1) / Excluded (x: x1, Sub y: y1) / top.pdf (t1), EXCLUDED = x.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

import pytest
import test_sharepoint_folder_filter_behaviour as folder_filter
from ms_graph_fakes import graph_error, page
from sharepoint_behaviour_fakes import (
    DRIVE_ID,
    SITE_ID,
    delta_path,
    delta_url,
    drive_path,
    drive_payload,
    serve_library_permissions,
)
from test_sharepoint_folder_filter_behaviour import (
    DEPTH,
    EXCLUDED,
    TREE,
    UNDER_EXCLUDED,
    Library,
    add_item,
    deep_folders,
    file,
    folder,
    heal,
    held_sync,
    inner_and_held_files,
    keep_written_under_excluded_while_held,
    set_filter,
    stored,
    sync,
    token,
)

from app.connectors.sources.microsoft.sharepoint_online.sync_health import (
    SharePointSyncIncomplete,
)

if TYPE_CHECKING:
    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

api = folder_filter.api  # the shared fixture
connector = folder_filter.connector  # the shared fixture
library = folder_filter.library  # the shared fixture
fresh_notice_backoff = folder_filter.fresh_notice_backoff  # the shared fixture

ALL_BACK = {"k", "k1", "kn", "i", "i1", "i2"}


async def maybe_incomplete(connector: SharePointConnector) -> bool:
    """One run; whether it ended incomplete."""
    try:
        await sync(connector)
    except SharePointSyncIncomplete:
        return True
    return False


def chain(library: Library, start: str, pages: list[list[dict[str, Any]]], end: str) -> None:
    """Serve ``pages`` as one delta from token ``start``, ending at ``end``."""
    tokens = [start, *[f"next-q{n}" for n in range(2, len(pages) + 1)]]
    for n, items in enumerate(pages):
        library.changes[tokens[n]] = (items, tokens[n + 1] if n + 1 < len(pages) else end)


def graph_gets(api: Any) -> int:  # noqa: ANN401
    return len([r for r in api.requests if r.url.host == "graph.microsoft.com" and r.method == "GET"])


def delta_calls(api: Any, drive_id: str = DRIVE_ID) -> int:  # noqa: ANN401
    return len(api.calls("GET", delta_path(drive_id)))


# ---- delta pages in any order, across 3+ pages ---------------------------------------------------------------------------


class TestThreeOrMorePages:
    @pytest.mark.parametrize(
        "order",
        [
            "inner|i1|keep",      # the folder back last, what is in it on the two pages before
            "keep|inner|i1",      # the folder back on page 1, its files on page 3
            "i1|keep|inner",
            "i2|inner|keep",      # a file added while held, reported with a new eTag, before its folder
            "kn|i1|inner|keep",   # four pages
            "inner|keep|i1",
        ],
    )
    async def test_what_was_added_while_held_comes_back_in_one_healthy_run(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any, order: str,  # noqa: ANN401
    ) -> None:
        await inner_and_held_files(connector, library, db)
        heal(library)
        back = folder("k", "Keep", children=3)
        add_item(library, back, "")
        reports = {
            "keep": back,
            "inner": folder("i", "Inner", "k", children=2),
            "i1": {**file("i1", "i1.pdf", "i"), "eTag": "e1-2"},
            "i2": {**file("i2", "i2.pdf", "i"), "eTag": "e2-2"},
            "kn": {**file("kn", "kn.pdf", "k"), "eTag": "en-2"},
        }
        for name in ("i1", "i2"):
            add_item(library, reports[name], "/Keep/Inner")
        add_item(library, reports["kn"], "/Keep")
        chain(library, "d4", [[reports[name]] for name in order.split("|")], "d5")

        await sync(connector)

        assert ALL_BACK <= stored(db), "in scope at the source after one healthy run"
        assert not UNDER_EXCLUDED & stored(db)
        assert library.listings("k") <= 1 and library.listings("i") <= 1
        assert token(checkpoints) == "d5"
        await sync(connector)
        assert ALL_BACK <= stored(db)

    async def test_deep_folders_reported_bottom_up_on_separate_pages_before_the_top_comes_back(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Keep/L1/.../L9 synced; a held run writes Keep under x; l9n is added at L9 while held. The healthy run's
        delta reports a changed file of L9, then L5, then L2, each on its own page, then Keep back at the root."""
        deep = deep_folders(library)
        await keep_written_under_excluded_while_held(connector, library, db)
        deep_path = "/Excluded/Keep" + "".join(f"/L{n}" for n in range(1, DEPTH + 1))
        add_item(library, file("l9n", "l9n.pdf", "l9"), deep_path)
        library.changes["d3"] = ([file("l9n", "l9n.pdf", "l9")], "d4")
        await held_sync(connector)
        assert "l9n" not in stored(db)
        heal(library)
        add_item(library, folder("k", "Keep", children=3), "")
        changed = {**file("l9f", "l9f.pdf", "l9"), "eTag": "e9-2"}
        library.items["l9f"] = changed
        chain(library, "d4", [[changed], [folder("l5", "L5", "l4", children=2)],
                              [folder("l2", "L2", "l1", children=2)], [folder("k", "Keep", children=3)]], "d5")

        await sync(connector)

        expected = {"k", "k1", "kn", "l9n", *deep, *[f"{d}f" for d in deep]}
        assert expected <= stored(db), sorted(expected - stored(db))
        assert all(library.listings(d) <= 1 for d in ["k", *deep])
        assert token(checkpoints) == "d5"


# ---- a held run cut short ---------------------------------------------------------------------------------------


class TestHeldAndCutShort:
    async def test_a_held_run_cut_short_after_writing_keep_under_x_then_back_across_pages(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """A held run writes Keep under x on page 1, and page 2 fails, so the token stays at page 2. While held, i2
        (in Inner) and kn (in Keep) are added. The fault ends and Keep is moved back; delta from page 2 reports
        Inner, then kn, then Keep, each on its own page."""
        add_item(library, folder("i", "Inner", "k"), "/Keep")
        add_item(library, file("i1", "i1.pdf", "i"), "/Keep/Inner")
        set_filter(connector, EXCLUDED)
        await sync(connector)
        library.serve("x", graph_error(503, "serviceNotAvailable"))
        moved_in = folder("k", "Keep", "x", children=2)
        add_item(library, moved_in, "/Excluded")
        library.changes["d1"] = ([moved_in], "next-p2")
        library.changes["next-p2"] = graph_error(500, "generalException")
        await held_sync(connector)
        assert db.records["k"].parent_external_record_id == "x"
        stored_link = (checkpoints.values_for(f"{SITE_ID}/{DRIVE_ID}") or {}).get("nextLink") or ""
        assert stored_link.endswith("next-p2"), "the cut-short run kept its place"
        add_item(library, file("i2", "i2.pdf", "i"), "/Excluded/Keep/Inner")
        add_item(library, file("kn", "kn.pdf", "k"), "/Excluded/Keep")
        heal(library)
        back = folder("k", "Keep", children=3)
        add_item(library, back, "")
        chain(library, "next-p2", [[folder("i", "Inner", "k", children=2)], [file("kn", "kn.pdf", "k")], [back]],
              "d5")

        await sync(connector)

        assert ALL_BACK <= stored(db), sorted(ALL_BACK - stored(db))
        assert not UNDER_EXCLUDED & stored(db)
        assert token(checkpoints) == "d5"


# ---- a removal that did not finish drops the library's token ----------------------------------------------------------------------


def refuse_deletes(db: Any, refused: set[str]) -> Any:  # noqa: ANN401
    delete = db.on_record_deleted

    async def refuse(record_id: str, **kwargs: object) -> None:
        if record_id in refused:
            raise RuntimeError("store refused the delete")
        await delete(record_id, **kwargs)

    db.on_record_deleted = refuse
    return delete


class TestTokenDrop:
    async def test_a_delete_that_fails_every_run_relists_once_per_run_and_never_loops(
        self, api: Any, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Keep moved into x, and the delete of Keep fails in every run: each run lists the library once in full
        (one delta call, no folder listing), ends incomplete, and leaves no token. Once the store accepts the delete,
        one run finishes the removal and the next is incremental again."""
        add_item(library, file("k2", "k2.pdf", "k"), "/Keep")
        set_filter(connector, EXCLUDED)
        await sync(connector)
        delete = refuse_deletes(db, {db.records["k"].id})
        add_item(library, folder("k", "Keep", "x", children=2), "/Excluded")
        library.changes["d1"] = ([folder("k", "Keep", "x", children=2)], "d2")
        for _ in range(3):
            before_delta = delta_calls(api)
            await maybe_incomplete(connector)
            assert token(checkpoints) is None
            assert delta_calls(api) - before_delta == 1, "one delta call per run: no loop"
            assert sum(library.listings(i) for i in ("k", "x", "y")) == 0
        assert "k" in stored(db) and not {"k1", "k2"} & stored(db)
        db.on_record_deleted = delete

        assert not await maybe_incomplete(connector)
        assert not ({"k", "k1", "k2"} | UNDER_EXCLUDED) & stored(db)
        assert token(checkpoints) == "d1"
        library.changes["d1"] = ([], "d2")
        before = delta_calls(api)
        await sync(connector)
        assert token(checkpoints) == "d2" and delta_calls(api) - before == 1

    @pytest.mark.xfail(strict=True, reason="a delete the store refuses on every run re-reads the library each run without telling the admin")
    async def test_the_admin_is_told_and_nothing_in_scope_is_lost_while_it_repeats(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        add_item(library, file("k2", "k2.pdf", "k"), "/Keep")
        set_filter(connector, EXCLUDED)
        await sync(connector)
        in_scope = {"t1"}
        refuse_deletes(db, {db.records["k2"].id})
        add_item(library, folder("k", "Keep", "x", children=2), "/Excluded")
        library.changes["d1"] = ([folder("k", "Keep", "x", children=2)], "d2")
        for _ in range(2):
            incomplete = await maybe_incomplete(connector)
            assert in_scope <= stored(db)
        titles = [str(n.get("title")) for n in connector._notification_service.sent]
        assert incomplete or any("remov" in t.lower() and "fail" in t.lower() for t in titles), (
            "a delete refused every run makes every run a full listing; nothing tells the admin", titles)
        assert not {"x", "x1", "y", "y1"} & stored(db)

    async def test_the_full_listing_after_a_drop_also_writes_what_changed_elsewhere(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """The run that drops the token stops reading pages into the token, but the next run's full listing must
        still see a change on a later page of the failing run (a new top file)."""
        add_item(library, file("k2", "k2.pdf", "k"), "/Keep")
        set_filter(connector, EXCLUDED)
        await sync(connector)
        delete = refuse_deletes(db, {db.records["k"].id})
        add_item(library, folder("k", "Keep", "x", children=2), "/Excluded")
        add_item(library, file("t2", "t2.pdf"), "")
        library.changes["d1"] = ([folder("k", "Keep", "x", children=2)], "next-p2")
        library.changes["next-p2"] = ([file("t2", "t2.pdf")], "d2")
        await maybe_incomplete(connector)
        assert token(checkpoints) is None
        assert "t2" in stored(db), "page 2 of the failing run is still written"
        db.on_record_deleted = delete
        assert not await maybe_incomplete(connector)
        assert {"t1", "t2"} <= stored(db)
        assert not {"k", "k1", "k2"} & stored(db)

    async def test_a_new_folder_moved_out_after_the_drop_in_the_same_run_is_complete_after_the_next_run(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """After the drop, the run lists no folder below (``not relist``): Sub (y) moved out of x on page 2 is
        written alone; the next run's full listing writes y1."""
        add_item(library, file("k2", "k2.pdf", "k"), "/Keep")
        set_filter(connector, EXCLUDED)
        await sync(connector)
        delete = refuse_deletes(db, {db.records["k"].id})
        add_item(library, folder("k", "Keep", "x", children=2), "/Excluded")
        out = folder("y", "Sub")
        add_item(library, out, "")
        add_item(library, file("y1", "y1.pdf", "y"), "/Sub")
        library.changes["d1"] = ([folder("k", "Keep", "x", children=2)], "next-p2")
        library.changes["next-p2"] = ([out], "d2")
        await maybe_incomplete(connector)
        assert token(checkpoints) is None
        db.on_record_deleted = delete
        assert not await maybe_incomplete(connector)
        assert {"y", "y1", "t1"} <= stored(db)
        assert not {"k", "k1", "k2", "x", "x1"} & stored(db)


# ---- two libraries ------------------------------------------------------------------------------------------------

OTHER = "b!drive-2"
OTHER_ROOT = "root-2"


def serve_other_library(api: Any, after: str = "o1") -> dict[str, Any]:  # noqa: ANN401
    """A second library on the site, with one file and no folder."""
    from ms_graph_fakes import json_response
    from sharepoint_behaviour_fakes import CREATED, MODIFIED, file_item

    api.on("GET", drive_path(), page([drive_payload(), drive_payload(OTHER, "Other")]))
    serve_library_permissions(api, drive_id=OTHER)
    root = {"id": OTHER_ROOT, "name": "root", "root": {}, "folder": {"childCount": 1}, "eTag": "r2",
            "createdDateTime": CREATED, "lastModifiedDateTime": MODIFIED, "parentReference": {"driveId": OTHER}}
    api.on("GET", f"/v1.0/drives/{OTHER}/root", root)
    z1 = file_item("z1", "z1.pdf", etag="ez", parent_id=OTHER_ROOT)
    z1["parentReference"]["driveId"] = OTHER
    del z1["parentReference"]["path"]
    state = {"changes": {}}

    def delta(request: Any) -> Any:  # noqa: ANN401
        tok = api.query(request).get("token")
        if tok is None:
            return json_response(page([root, z1], delta_link=delta_url(after, OTHER)))
        items, nxt = state["changes"].get(tok, ([], tok))
        return json_response(page(items, delta_link=delta_url(nxt, OTHER)))

    api.on("GET", delta_path(OTHER), delta)
    api.on("GET", f"/v1.0/drives/{OTHER}/items/z1", {**z1, "parentReference": {"driveId": OTHER, "id": OTHER_ROOT,
                                                                                "path": f"/drives/{OTHER}/root:"}})
    return state


def other_token(checkpoints: Any) -> str | None:  # noqa: ANN401
    link = (checkpoints.values_for(f"{SITE_ID}/{OTHER}") or {}).get("deltaLink")
    return link.rsplit("token=", 1)[-1] if link else None


class TestTwoLibraries:
    async def test_one_library_drops_its_token_the_other_keeps_reading_changes(
        self, api: Any, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        state = serve_other_library(api)
        add_item(library, file("k2", "k2.pdf", "k"), "/Keep")
        set_filter(connector, EXCLUDED)
        await sync(connector)
        assert "z1" in stored(db), "the second library is synced"
        assert other_token(checkpoints) == "o1"
        delete = refuse_deletes(db, {db.records["k"].id})
        add_item(library, folder("k", "Keep", "x", children=2), "/Excluded")
        library.changes["d1"] = ([folder("k", "Keep", "x", children=2)], "d2")
        state["changes"]["o1"] = ([], "o2")

        await maybe_incomplete(connector)

        assert token(checkpoints) is None
        assert other_token(checkpoints) == "o2", "the other library's token moves on"
        full_other_before = len([r for r in api.calls("GET", delta_path(OTHER)) if "token" not in str(r.url)])
        db.on_record_deleted = delete
        state["changes"]["o2"] = ([], "o3")
        assert not await maybe_incomplete(connector)
        full_other_after = len([r for r in api.calls("GET", delta_path(OTHER)) if "token" not in str(r.url)])
        assert full_other_after == full_other_before, "the other library is not listed in full"
        assert other_token(checkpoints) == "o3" and token(checkpoints) == "d1"
        assert "z1" in stored(db)


# ---- cost of the full relist -------------------------------------------------------------------------------------


class TestRelistCost:
    @pytest.mark.parametrize("size", [10, 200])
    async def test_what_the_relist_costs_against_an_incremental_run(
        self, api: Any, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
        size: int,
    ) -> None:
        """A library of ``size`` more files at the root. Measured: Graph GETs of the run after a failed delete (the
        full listing) against one ordinary incremental run with the same one change. Printed, and bounded: the
        relist is one delta listing, plus at most a constant per item; no folder is listed."""
        for n in range(size):
            add_item(library, file(f"f{n}", f"f{n}.pdf"), "")
        add_item(library, file("k2", "k2.pdf", "k"), "/Keep")
        set_filter(connector, EXCLUDED)
        await sync(connector)
        library.changes["d1"] = ([{**file("t1", "top.pdf"), "eTag": "e2"}], "d2")
        before = graph_gets(api)
        await sync(connector)
        incremental = graph_gets(api) - before
        delete = refuse_deletes(db, {db.records["k"].id})
        add_item(library, folder("k", "Keep", "x", children=2), "/Excluded")
        library.changes["d2"] = ([folder("k", "Keep", "x", children=2)], "d3")
        await maybe_incomplete(connector)
        assert token(checkpoints) is None
        db.on_record_deleted = delete
        before = graph_gets(api)
        assert not await maybe_incomplete(connector)
        relist = graph_gets(api) - before
        assert sum(library.listings(i) for i in ("k", "x", "y")) == 0
        assert relist <= incremental + 2 * (size + len(TREE) + 3), (incremental, relist)


# ---- over-admit attacks on left_out ------------------------------------------------------------------------------


class TestLeftOutAdmitsNothingExcluded:
    async def test_a_file_left_out_under_x_is_not_written_when_another_folder_is_listed(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Page 1 reports y1 (in x/Sub), left out. Page 2 reports Keep back from a held run; its listing lists
        Keep's real children only. y1 stays out."""
        await keep_written_under_excluded_while_held(connector, library, db)
        heal(library)
        back = folder("k", "Keep", children=2)
        add_item(library, back, "")
        y1 = {**file("y1", "y1.pdf", "y"), "eTag": "e-y1-2"}
        library.items["y1"] = y1
        chain(library, "d3", [[y1], [back]], "d4")

        await sync(connector)

        assert {"k", "k1", "kn"} <= stored(db)
        assert not UNDER_EXCLUDED & stored(db)

    async def test_back_in_then_listed_then_back_under_x_on_a_later_page_removes_all(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Inner left out on page 1, Keep back and listed on page 2 (Inner re-placed and written), then Keep reported
        under x again on page 3: nothing of Keep is kept at the end of the run."""
        await inner_and_held_files(connector, library, db)
        heal(library)
        back = folder("k", "Keep", children=3)
        add_item(library, back, "")
        again = {**folder("k", "Keep", "x", children=3), "eTag": "e-k-again"}
        chain(library, "d4", [[folder("i", "Inner", "k", children=2)], [back], [again]], "d5")

        with contextlib.suppress(SharePointSyncIncomplete):
            await sync(connector)

        assert not (ALL_BACK | UNDER_EXCLUDED) & stored(db), sorted((ALL_BACK | UNDER_EXCLUDED) & stored(db))


# ---- a delete refused without a folder filter, a failed token delete, a half removal then back -------------


def full_listings(api: Any) -> int:  # noqa: ANN401
    return len([r for r in api.calls("GET", delta_path()) if "token" not in str(r.url)])


class TestNoFolderFilter:
    async def test_a_refused_delete_without_a_folder_filter_never_drops_the_token(
        self, api: Any, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """No folder filter: a file deleted at the source whose store delete is refused. The round-4 trigger is only
        for a found-outside removal, so no run here lists the library in full again (main's behaviour)."""
        set_filter(connector)
        await sync(connector)
        assert token(checkpoints) == "d1"
        listings = full_listings(api)
        refuse_deletes(db, {db.records["k1"].id})
        library.items.pop("k1")
        gone = {**file("k1", "keep.pdf", "k"), "deleted": {"state": "deleted"}}
        library.changes["d1"] = ([gone], "d2")
        for _ in range(2):
            await maybe_incomplete(connector)
        assert full_listings(api) == listings, "no full listing without a folder filter"
        assert token(checkpoints) is not None


class TestForgetFails:
    async def test_a_token_delete_that_fails_after_a_half_failed_removal_loses_nothing(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Double fault: the delete of k2 is refused, and the delete of the library's token fails once. Then Keep is
        moved back to the root before the next run. Two healthy runs: k1 and k2 are stored again."""
        add_item(library, file("k2", "k2.pdf", "k"), "/Keep")
        set_filter(connector, EXCLUDED)
        await sync(connector)
        delete = refuse_deletes(db, {db.records["k2"].id})
        forget = checkpoints.delete_sync_point
        failed: list[str] = []

        async def fail_once(key: str) -> None:
            if not failed:
                failed.append(key)
                raise RuntimeError("kv store unavailable")
            await forget(key)

        checkpoints.delete_sync_point = fail_once
        moved_in = folder("k", "Keep", "x", children=2)
        add_item(library, moved_in, "/Excluded")
        library.changes["d1"] = ([moved_in], "d2")
        with contextlib.suppress(Exception):
            await sync(connector)
        db.on_record_deleted = delete
        back = folder("k", "Keep", children=2)
        add_item(library, back, "")
        library.changes["d1"] = ([back], "d3")
        library.changes["d2"] = ([back], "d3")
        for _ in range(2):
            await maybe_incomplete(connector)
        assert {"k", "k1", "k2"} <= stored(db), sorted({"k", "k1", "k2"} - stored(db))


class TestHalfRemovalThenBackInTheSameRun:
    async def test_keep_in_on_page_one_half_removed_back_on_page_two(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Page 1 reports Keep moved into x; the removal deletes k1 and fails on k2 (the token is dropped). Page 2 of
        the same run reports Keep back at the root. relist is set, so no folder is listed in this run. After one
        more run (the full listing), k1 and k2 are stored."""
        add_item(library, file("k2", "k2.pdf", "k"), "/Keep")
        set_filter(connector, EXCLUDED)
        await sync(connector)
        delete = refuse_deletes(db, {db.records["k2"].id})
        moved_in = folder("k", "Keep", "x", children=2)
        back = {**folder("k", "Keep", children=2), "eTag": "e-k-back"}
        add_item(library, back, "")
        library.changes["d1"] = ([moved_in], "next-p2")
        library.changes["next-p2"] = ([back], "d2")
        await maybe_incomplete(connector)
        assert token(checkpoints) is None
        db.on_record_deleted = delete
        assert not await maybe_incomplete(connector)
        assert {"k", "k1", "k2", "t1"} <= stored(db), sorted({"k", "k1", "k2", "t1"} - stored(db))
        assert not UNDER_EXCLUDED & stored(db)
        assert token(checkpoints) == "d1"
