"""SharePoint folder filter: what one delta run sees in several steps, and what a reindex reads before it decides.

World: root / Keep (k: k1) / Excluded (x: x1, Sub y: y1) / top.pdf (t1), EXCLUDED = x.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

import test_sharepoint_folder_filter_behaviour as folder_filter
from ms_graph_fakes import graph_error
from sharepoint_behaviour_fakes import DRIVE_ID
from test_sharepoint_folder_filter_behaviour import (
    EXCLUDED,
    ROOT,
    ROOT_RECORD,
    Library,
    add_item,
    file,
    folder,
    heal,
    held_sync,
    inner_and_held_files,
    published,
    read_of,
    reindexed_world,
    set_filter,
    stored,
    sync,
    token,
)

from app.connectors.sources.microsoft.sharepoint_online.sync_health import (
    SharePointSyncIncomplete,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    import httpx

    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

api = folder_filter.api  # the shared fixture
connector = folder_filter.connector  # the shared fixture
library = folder_filter.library  # the shared fixture
fresh_notice_backoff = folder_filter.fresh_notice_backoff  # the shared fixture


def answers_in_turn(api: Any, path: str, *answers: object) -> None:  # noqa: ANN401
    """Serve ``answers`` one per request to ``path``, the last one from then on."""
    pending = list(answers)

    def answer(request: httpx.Request) -> httpx.Response:
        current = pending.pop(0) if len(pending) > 1 else pending[0]
        return api._render(current, request)

    api.on("GET", path, answer)


def fail_processing(connector: SharePointConnector, item_id: str) -> Callable[[], None]:
    """Make processing the item fail, as a failed write of its change does; returns the undo."""
    process = connector._process_drive_item

    async def failing(item: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if item.id == item_id:
            raise RuntimeError("write failed")
        return await process(item, *args, **kwargs)

    connector._process_drive_item = failing

    def undo() -> None:
        connector._process_drive_item = process

    return undo


class TestOneRun:
    async def test_a_later_delta_report_of_what_a_listing_wrote_still_reads_its_permissions(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Sub moves out of x and is listed on page 1; page 2 reports y1 at the eTag listed. A sharing-only change
        leaves the eTag alone, so only that report's read of its permissions sees a grant revoked since the listing."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        moved = folder("y", "Sub")
        add_item(library, moved, "")
        library.changes["d1"] = ([moved], "next-p2")
        library.changes["next-p2"] = ([file("y1", "y1.pdf", "y")], "d2")
        before = len(db.permission_updates)

        await sync(connector)

        assert {"y", "y1"} <= stored(db)
        replaced = [record.external_record_id for record, _ in db.permission_updates[before:]]
        assert replaced == ["y1"], "page 2's report of y1 replaces its grants as read then"
        assert library.listings("y") == 1
        assert token(checkpoints) == "d2"

    async def test_a_folder_listed_then_removed_then_back_in_one_run_comes_back_with_what_is_in_it(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Page 1 moves Sub out of x (listed, y1 written); page 2 moves it back (removed with y1); page 3 moves it
        out again. Delta does not report y1 again, so the run lists Sub again."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        out = folder("y", "Sub")
        add_item(library, out, "")
        library.changes["d1"] = ([out], "next-p2")
        library.changes["next-p2"] = ([{**folder("y", "Sub", "x"), "eTag": "e-y-2"}], "next-p3")
        library.changes["next-p3"] = ([{**out, "eTag": "e-y-3"}], "d2")

        await sync(connector)

        assert {"y", "y1"} <= stored(db)
        assert not {"x", "x1"} & stored(db)
        assert library.listings("y") == 2

    async def test_a_file_whose_new_folder_cannot_be_read_is_kept_when_its_old_folder_moves_into_x(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """One page: Keep moves into x, and keep.pdf moves out of Keep into z, which cannot be read. Where keep.pdf
        is cannot be told, so it is not removed with Keep, and Keep, which still holds it in the store, is kept."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        library.serve("z", graph_error(403, "accessDenied"))
        library.changes["d1"] = ([folder("k", "Keep", "x"), file("k1", "keep.pdf", "z", etag="e2")], "d2")

        with contextlib.suppress(SharePointSyncIncomplete):
            await sync(connector)

        assert "k1" in stored(db)
        assert db.records["k1"].parent_external_record_id == "k", "neither written nor removed"

    async def test_a_file_whose_new_folder_cannot_be_read_is_kept_when_a_later_page_moves_its_old_folder_into_x(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """Page 1: keep.pdf moves out of Keep into z, which cannot be read. Page 2 (and page 3, with nothing about
        keep.pdf): Keep moves into x. Where keep.pdf is still cannot be told, so no later page removes it with Keep,
        and Keep, which still holds it in the store, is kept."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        library.serve("z", graph_error(403, "accessDenied"))
        library.changes["d1"] = ([file("k1", "keep.pdf", "z", etag="e2")], "next-p2")
        library.changes["next-p2"] = ([file("t1", "top.pdf", ROOT, etag="e2")], "next-p3")
        library.changes["next-p3"] = ([folder("k", "Keep", "x")], "d2")

        with contextlib.suppress(SharePointSyncIncomplete):
            await sync(connector)

        assert {"k", "k1"} <= stored(db)
        assert db.records["k1"].parent_external_record_id == "k", "neither written nor removed"

    async def test_a_file_placed_by_a_later_page_no_longer_keeps_its_old_folder_when_that_moves_into_x(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """Page 1: keep.pdf moves into z, which cannot be read. Page 2 reports it at the root, so it is placed and
        written there. Page 3 moves Keep into x: Keep no longer holds it, so Keep goes, and keep.pdf stays."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        library.serve("z", graph_error(403, "accessDenied"))
        library.changes["d1"] = ([file("k1", "keep.pdf", "z", etag="e2")], "next-p2")
        library.changes["next-p2"] = ([file("k1", "keep.pdf", ROOT, etag="e3")], "next-p3")
        library.changes["next-p3"] = ([folder("k", "Keep", "x")], "d2")

        with contextlib.suppress(SharePointSyncIncomplete):
            await sync(connector)

        assert "k1" in stored(db)
        assert "k" not in stored(db)

    async def test_a_file_whose_move_out_was_not_written_is_kept_when_a_later_page_moves_its_old_folder_into_x(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """Page 1: keep.pdf moves out of Keep to the root, in scope, but its write fails, so the store still has it
        under Keep. Page 2 moves Keep into x. keep.pdf is not removed with Keep, and Keep, which still holds it in
        the store, is kept."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        fail_processing(connector, "k1")
        library.changes["d1"] = ([file("k1", "keep.pdf", ROOT, etag="e2")], "next-p2")
        library.changes["next-p2"] = ([folder("k", "Keep", "x")], "d2")

        with contextlib.suppress(SharePointSyncIncomplete):
            await sync(connector)

        assert {"k", "k1"} <= stored(db)
        assert db.records["k1"].parent_external_record_id == "k", "neither written nor removed"

    async def test_a_file_a_listing_could_not_write_is_kept_when_a_later_page_moves_its_old_folder_into_x(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """Page 1: Sub moves out of x and is listed; keep.pdf, moved from Keep into Sub, is met there but its write
        fails, so the store still has it under Keep. Page 2 moves Keep into x. keep.pdf is not removed with Keep, and
        Keep, which still holds it in the store, is kept."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        fail_processing(connector, "k1")
        out = folder("y", "Sub", children=2)
        add_item(library, out, "")
        add_item(library, file("k1", "keep.pdf", "y", etag="e2"), "/Sub")
        library.changes["d1"] = ([out], "next-p2")
        library.changes["next-p2"] = ([folder("k", "Keep", "x")], "d2")

        with contextlib.suppress(SharePointSyncIncomplete):
            await sync(connector)

        assert library.listings("y") == 1
        assert {"k", "k1"} <= stored(db)
        assert db.records["k1"].parent_external_record_id == "k", "neither written nor removed"

    async def test_a_folder_whose_listing_failed_is_kept_when_a_later_page_reports_its_old_folder_in_x(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """A held run wrote Keep under x, with Inner (i1) still under it. Page 1 moves Inner out to the root; its
        listing fails on i2, so Inner is written where it is now, without its eTag. Page 2 reports Keep in x again.
        Neither Inner nor what is under it is removed with Keep."""
        await inner_and_held_files(connector, library, db)
        heal(library)
        fail_processing(connector, "i2")
        out = folder("i", "Inner", children=2)
        add_item(library, out, "")
        library.changes["d4"] = ([out], "next-p2")
        library.changes["next-p2"] = ([{**folder("k", "Keep", "x"), "eTag": "e-k-2"}], "d5")

        with contextlib.suppress(SharePointSyncIncomplete):
            await sync(connector)

        assert library.listings("i") == 1
        assert {"i", "i1"} <= stored(db)
        assert db.records["i"].parent_external_record_id != "k" and db.records["i"].external_revision_id is None

    async def test_a_file_whose_change_was_not_written_and_cannot_be_read_back_defers_the_runs_removals(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Page 1: keep.pdf moves out of Keep to the root, but its write fails, and so does the read of its stored
        record, so it cannot be kept out of a removal. Page 2 moves Keep into x: no removal runs in this run, and the
        token stays. The next run reads both pages again, writes keep.pdf at the root and then removes Keep."""
        set_filter(connector, EXCLUDED)
        await sync(connector)
        restore = fail_processing(connector, "k1")
        read = db.get_record_by_external_id

        async def k1_unreadable(connector_id: str, external_id: str, **kwargs: Any) -> Any:  # noqa: ANN401
            if external_id == "k1":
                raise RuntimeError("store read failed")
            return await read(connector_id, external_id, **kwargs)

        db.get_record_by_external_id = k1_unreadable
        library.changes["d1"] = ([file("k1", "keep.pdf", ROOT, etag="e2")], "next-p2")
        library.changes["next-p2"] = ([folder("k", "Keep", "x")], "d2")

        with contextlib.suppress(SharePointSyncIncomplete):
            await sync(connector)

        assert {"k", "k1"} <= stored(db)
        assert db.records["k1"].parent_external_record_id == "k", "neither written nor removed"
        assert token(checkpoints) == "d1"

        restore()
        db.get_record_by_external_id = read
        await sync(connector)

        assert "k1" in stored(db)
        assert db.records["k1"].parent_external_record_id == ROOT_RECORD
        assert "k" not in stored(db)
        assert token(checkpoints) == "d2"

    async def test_a_folder_a_held_run_wrote_under_x_is_listed_when_its_parent_comes_back_later_in_the_run(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
    ) -> None:
        """Still held: page 1 reports Inner, under Keep, which the store has under x, so it is written there without
        its children; page 2 reports Keep back at the root, and its listing meets Inner. i2, added to Inner while
        held, is written by that listing: delta does not report it again."""
        await inner_and_held_files(connector, library, db)
        back = folder("k", "Keep", children=3)
        add_item(library, back, "")
        library.changes["d4"] = ([folder("i", "Inner", "k", children=2)], "next-p2")
        library.changes["next-p2"] = ([back], "d5")

        await held_sync(connector)
        heal(library)
        await sync(connector)

        assert {"k", "k1", "kn", "i", "i1", "i2"} <= stored(db)
        assert library.listings("i") == 1


class TestReindexReads:
    async def test_a_file_whose_folder_moved_into_x_is_not_published_by_a_reindex_alone(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """Without the check before it, the reindex places the file with its folders read afresh too."""
        await reindexed_world(connector, db)
        library.serve("k", read_of(folder("k", "Keep", "x"), "/Excluded"))

        await connector.reindex_records([db.records["k1"]])

        assert "k1" not in published(db)
        assert "k1" not in stored(db)

    async def test_a_file_read_on_the_second_try_is_checked_like_one_read_on_the_first(
        self, connector: SharePointConnector, api: Any, db: Any,  # noqa: ANN401
    ) -> None:
        await reindexed_world(connector, db)
        answers_in_turn(api, f"/v1.0/drives/{DRIVE_ID}/items/k1", graph_error(403, "accessDenied"),
                        read_of(file("k1", "keep.pdf", "x"), "/Excluded"))

        await connector.reindex_records([db.records["k1"]])

        assert "k1" not in published(db)
        assert "k1" not in stored(db)

    async def test_a_folder_moved_into_x_keeps_what_moved_out_of_it_when_reindexed(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """Keep is in x now; keep.pdf left it for the root, and the store still has it under Keep. Reindexing Keep
        removes nothing under it: the next sync places keep.pdf."""
        await reindexed_world(connector, db)
        library.serve("k", read_of(folder("k", "Keep", "x"), "/Excluded"))
        library.serve("k1", read_of(file("k1", "keep.pdf", ROOT, etag="e2")))

        await connector.reindex_records([db.records["k"]])

        assert "k1" in stored(db)
        assert "k" not in published(db)

    async def test_a_folder_gone_at_the_source_keeps_what_the_store_still_has_under_it_when_reindexed(
        self, connector: SharePointConnector, library: Library, db: Any,  # noqa: ANN401
    ) -> None:
        """keep.pdf moved to the root, then Keep was deleted; the store still has keep.pdf under Keep. Reindexing Keep
        leaves both for the sync, which places keep.pdf, and does not send Keep. A folder with nothing under it goes."""
        await reindexed_world(connector, db)
        library.serve("k", graph_error(404, "itemNotFound"))
        library.serve("k1", read_of(file("k1", "keep.pdf", ROOT, etag="e2")))

        await connector.reindex_records([db.records["k"]])

        assert {"k", "k1"} <= stored(db)
        assert "k" not in published(db)

        del db.records["k1"]
        await connector.reindex_records([db.records["k"]])

        assert "k" not in stored(db) and "k" not in published(db)
