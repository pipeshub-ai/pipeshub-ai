"""SharePoint folder filter: a run stopped mid-removal loses nothing, and the items a full relist processes."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

import pytest
import test_sharepoint_folder_filter_behaviour as folder_filter
from test_sharepoint_folder_filter_behaviour import (
    EXCLUDED,
    Library,
    add_item,
    file,
    folder,
    set_filter,
    stored,
    sync,
)
from test_sharepoint_folder_filter_removal_cut_short import (  # noqa: F401
    graph_gets,
    maybe_incomplete,
    refuse_deletes,
)

if TYPE_CHECKING:
    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

api = folder_filter.api  # the shared fixture
connector = folder_filter.connector  # the shared fixture
library = folder_filter.library  # the shared fixture
fresh_notice_backoff = folder_filter.fresh_notice_backoff  # the shared fixture


def writes(db: Any) -> int:  # noqa: ANN401
    return sum(len(b) for b in db.record_batches) + len(db.content_updates) + len(db.metadata_updates)


class TestStoppedMidRemoval:
    """The run is stopped (the task cancelled, as on a restart) during a found-outside removal: the library's token must
    already be gone, or what was removed before the stop never comes back once the folder moves back."""

    @pytest.mark.parametrize("stop_at", ["k2", "k"])
    async def test_a_run_stopped_during_the_removal_then_the_folder_back_loses_nothing(
        self, connector: SharePointConnector, library: Library, db: Any, checkpoints: Any,  # noqa: ANN401
        stop_at: str,
    ) -> None:
        import asyncio

        add_item(library, file("k2", "k2.pdf", "k"), "/Keep")
        set_filter(connector, EXCLUDED)
        await sync(connector)
        delete = db.on_record_deleted
        stop_id = db.records[stop_at].id

        async def stop(record_id: str, **kwargs: object) -> None:
            if record_id == stop_id:
                raise asyncio.CancelledError
            await delete(record_id, **kwargs)

        db.on_record_deleted = stop
        moved_in = folder("k", "Keep", "x", children=2)
        add_item(library, moved_in, "/Excluded")
        library.changes["d1"] = ([moved_in], "d2")
        with contextlib.suppress(BaseException):
            await sync(connector)
        db.on_record_deleted = delete
        back = folder("k", "Keep", children=2)
        add_item(library, back, "")
        library.changes["d1"] = ([back], "d3")
        for _ in range(2):
            await maybe_incomplete(connector)
        assert {"k", "k1", "k2"} <= stored(db), sorted({"k", "k1", "k2"} - stored(db))
