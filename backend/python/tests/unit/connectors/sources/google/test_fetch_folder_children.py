"""A folder's children are listed in full, or the listing says it was not."""

import ast
import inspect
import logging
from types import ModuleType, SimpleNamespace

import httplib2
import pytest
from googleapiclient.errors import HttpError

from app.config.constants.arangodb import MimeTypes
from app.connectors.sources.google.common.connector_google_exceptions import (
    GoogleDriveError,
)
from app.connectors.sources.google.drive.individual import connector as individual
from app.connectors.sources.google.drive.team import connector as team
from app.connectors.sources.google.drive.utils.drive_pagination import DrivePageWalk
from app.connectors.sources.google.drive.utils.folder_filter_utils import (
    UnlistedScope,
    build_tracked_folder_ids,
    fetch_folder_children,
)


def _http_error(status: int, reason: str | None = None) -> HttpError:
    error = HttpError(httplib2.Response({"status": status}), b"{}")
    error.error_details = [{"reason": reason}] if reason else []
    return error


class _Drive:
    def __init__(self, page: object, probe: object = None) -> None:
        self.page = page
        self.probe = probe
        self.gets: list[dict] = []
        self.lists: list[dict] = []

    async def files_get(self, **params: object) -> object:
        self.gets.append(params)
        if isinstance(self.probe, Exception):
            raise self.probe
        return self.probe or {}

    async def files_list(self, **params: object) -> object:
        self.lists.append(params)
        return self.page


async def _children(drive: _Drive, **kwargs: object) -> list[dict]:
    async def provider() -> _Drive:
        return drive

    found: list[dict] = []
    async for batch in fetch_folder_children("folder", set(), provider, fields="files(id)", **kwargs):
        found.extend(batch)
    return found


async def test_a_rate_limited_drive_lookup_fails_instead_of_listing_the_user_corpus() -> None:
    drive = _Drive({"files": []}, probe=_http_error(403, "rateLimitExceeded"))

    with pytest.raises(HttpError):
        await _children(drive)

    assert drive.lists == []


async def test_a_folder_that_is_gone_falls_back_to_the_user_corpus() -> None:
    drive = _Drive({"files": [{"id": "child"}]}, probe=_http_error(404))

    assert [c["id"] for c in await _children(drive)] == ["child"]
    assert "driveId" not in drive.lists[0]


async def test_a_known_drive_skips_the_lookup_and_lists_that_drive() -> None:
    drive = _Drive({"files": [{"id": "child"}]}, probe=_http_error(403, "rateLimitExceeded"))

    await _children(drive, folder_drive_id="sd-1")

    assert drive.gets == []
    assert drive.lists[0]["corpora"] == "drive"
    assert drive.lists[0]["driveId"] == "sd-1"


async def test_an_incomplete_page_raises_when_there_is_no_walk_to_record_it() -> None:
    drive = _Drive({"files": [{"id": "child"}], "incompleteSearch": True})

    with pytest.raises(GoogleDriveError):
        await _children(drive, drive_scoped=False)


async def test_an_incomplete_page_marks_the_walk_and_keeps_its_children() -> None:
    drive = _Drive({"files": [{"id": "child"}], "incompleteSearch": True})
    walk = DrivePageWalk()

    assert [c["id"] for c in await _children(drive, drive_scoped=False, walk=walk)] == ["child"]
    assert walk.incomplete


@pytest.mark.parametrize(
    "page",
    [{"files": [{"id": "sub"}], "incompleteSearch": True}, ["not", "a", "page"]],
    ids=["incompleteSearch", "non-dict"],
)
async def test_a_partial_subfolder_page_fails_the_expansion(page: object) -> None:
    drive = _Drive(page)

    async def provider() -> _Drive:
        return drive

    with pytest.raises(GoogleDriveError):
        await build_tracked_folder_ids(["pick"], provider, logging.getLogger(__name__))


@pytest.mark.parametrize(
    ("module", "others"),
    [
        # A full sync's walks keep no page token when they fail; a shortcut's failure is owed by _materialize_shortcuts.
        (individual, {"_sync_shared_with_me", "_sync_tracked_folders_in_drive", "_materialize_shortcuts"}),
        (team, {"_expand_shared_folders", "_materialize_shortcuts"}),
    ],
    ids=["personal", "Workspace"],
)
def test_a_feed_lists_a_folder_in_one_place(module: ModuleType, others: set[str]) -> None:
    """A listing that fails in a feed must keep no later change waiting, which `_list_below` sees to."""
    callers = set()

    def visit(node: ast.AST, method: str) -> None:
        for child in ast.iter_child_nodes(node):
            inside = method or (child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else "")
            if isinstance(child, ast.Name) and child.id == "fetch_folder_children":
                callers.add(inside)
            visit(child, inside)

    visit(ast.parse(inspect.getsource(module)), "")
    assert callers == {"_list_below", *others}


@pytest.mark.parametrize(("stored", "parent"), [(True, "low"), (False, "low"), (False, "box")])
async def test_what_lies_below_a_folder_that_left_the_selection_left_with_it(stored: bool, parent: str) -> None:
    """While ``inner`` can't be listed: ``leaf`` is seen in it, below ``box``, before ``box`` is reported in another place."""
    folder = MimeTypes.GOOGLE_DRIVE_FOLDER.value
    above = {"low": "box", "box": "inner", "away": None}

    async def files_get(*, fileId: str, **_: object) -> dict:
        return {"parents": [above[fileId]] if above[fileId] else [], "ownedByMe": True}

    async def source() -> SimpleNamespace:
        return SimpleNamespace(files_get=files_get)

    async def below(_connector: str, parent: str) -> list[SimpleNamespace]:
        held = {"inner": "box", "box": "low"} if stored else {}
        return [SimpleNamespace(mime_type=folder, external_record_id=held[parent])] if parent in held else []

    processor, log, tracked, scope = SimpleNamespace(get_records_by_parent=below), logging.getLogger("test"), {"picked", "inner"}, UnlistedScope()
    await scope.keep_stored({"inner"}, tracked, processor, "c1")
    assert await scope.contains({"id": "leaf", "parents": [parent]}, tracked, source, log)

    above["box"] = "away"
    box = {"id": "box", "mimeType": folder, "parents": ["away"]}
    assert not await scope.contains(box, tracked, source, log)
    await scope.forget("box", tracked, processor, "c1")
    assert tracked == {"picked", "inner"}
    for item in ({"id": "leaf", "parents": [parent]}, {"id": "low", "mimeType": folder, "parents": ["box"]}, box):
        assert await scope.contains(item, tracked, source, log) is False
    assert tracked == {"picked", "inner"}
