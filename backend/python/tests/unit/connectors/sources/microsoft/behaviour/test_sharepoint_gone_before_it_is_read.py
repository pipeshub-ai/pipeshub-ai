"""SharePoint Online: an item that a library's change list names, and that is not there any more when it is read.

Microsoft answers "not found" for one that was deleted since and for one that moved to another library.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from ms_graph_fakes import graph_error
from sharepoint_behaviour_fakes import guid_etag
from test_sharepoint_move_between_libraries import (  # noqa: F401
    ARCHIVE,
    DOCS,
    ORDERS,
    assert_found_where_it_is,
    company,
    connector,
    no_pace,
    sync,
)

if TYPE_CHECKING:
    from ms_graph_fakes import FakeRecordsDb
    from test_sharepoint_move_between_libraries import Company

    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

UNIQUE_IDS = {"file": "a" * 8 + "-0000-0000-0000-000000000001", "folder": "a" * 8 + "-0000-0000-0000-000000000002"}


def named_too_late(company: Company, drive: str, *items: str) -> None:  # noqa: F811
    """The library's next change list names the items as they are there now; every read of them there says "not found"."""
    for item in items:
        company.changes[drive][item] = company._item(item) | {"eTag": guid_etag(UNIQUE_IDS[item])}
        for path in ("", "/permissions"):
            company.api.on("GET", f"/v1.0/drives/{drive}/items/{item}{path}", graph_error(404, "itemNotFound"))


@ORDERS
async def test_what_moved_to_another_library_before_it_was_read_is_found_there(
    connector: SharePointConnector, company: Company, db: FakeRecordsDb, old: str, new: str,  # noqa: F811
) -> None:
    company.add("file", old)
    company.add("folder", old)
    company.add("inside", old, "folder")
    assert await sync(connector)

    named_too_late(company, old, "file", "folder")
    still_named = dict(company.changes[old])
    company.move("file", new)
    company.move("folder", new)
    left = company.changes[old]
    company.changes[old] = still_named
    await sync(connector)
    assert_found_where_it_is(db, company)

    company.changes[old] = left
    assert await sync(connector)
    assert_found_where_it_is(db, company)


@pytest.mark.parametrize(("old", "new"), [(DOCS, DOCS), (ARCHIVE, DOCS), (DOCS, ARCHIVE)],
                         ids=["in one library", "its new library is read first", "its old library is read first"])
async def test_what_moved_into_a_folder_that_was_deleted_before_it_was_read_is_gone(
    connector: SharePointConnector, company: Company, db: FakeRecordsDb, old: str, new: str,  # noqa: F811
) -> None:
    company.add("file", old)
    company.add("folder", new)
    company.add("stays", old)
    assert await sync(connector)

    if old != new:
        company.move("file", new)
    company.places["file"] = (new, "folder")
    named_too_late(company, new, "file")
    del company.places["file"]
    await sync(connector)
    assert "file" not in db.records, "nobody can open it at the source"

    company.delete("folder")
    assert await sync(connector)
    assert set(company.places) == {"stays"}
    assert_found_where_it_is(db, company)
