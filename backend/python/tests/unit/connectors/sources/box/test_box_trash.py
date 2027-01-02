"""The trash as Box documents it: ``item_status`` (active, trashed, deleted) and the item's own trash read, never an
undocumented error code."""

from __future__ import annotations

from typing import Any

import pytest

from app.connectors.sources.box.pickers import folder_option
from app.connectors.sources.box.trash import TRASH_FIELDS, in_trash, is_gone
from app.sources.client.box.box import BoxResponse


class _View:
    def __init__(self, answer: BoxResponse) -> None:
        self.answer, self.asked = answer, []

    async def trashed_item_get(self, item_id: str, *, is_folder: bool, fields: str | None = None) -> BoxResponse:
        self.asked.append((item_id, is_folder, fields))
        return self.answer


def _plain(data: Any) -> dict[str, Any]:  # noqa: ANN401
    return dict(data or {})


@pytest.mark.parametrize(("status", "gone"), [("active", False), ("trashed", True), ("deleted", True), (None, False)])
def test_trashed_and_deleted_are_gone(status: str | None, gone: bool) -> None:
    assert is_gone({"id": "1", "item_status": status}) is gone


def test_no_entry_is_not_gone() -> None:
    assert not is_gone(None) and not is_gone({})


async def test_the_trash_read_finding_the_item_says_it_is_in_the_trash() -> None:
    view = _View(BoxResponse(success=True, data={"id": "7", "type": "file", "item_status": "trashed"}))
    assert await in_trash(view, "7", is_folder=False, to_dict=_plain)
    assert view.asked == [("7", False, TRASH_FIELDS)]


async def test_a_404_from_the_trash_read_is_not_the_trash() -> None:
    view = _View(BoxResponse(success=False, status=404, code="not_found"))
    assert not await in_trash(view, "7", is_folder=True, to_dict=_plain)


async def test_an_error_code_alone_never_names_the_trash() -> None:
    # Box's ClientError.code lists no "trashed": a read answering it is judged by the trash read only.
    view = _View(BoxResponse(success=False, status=404, code="trashed"))
    assert not await in_trash(view, "7", is_folder=False, to_dict=_plain)


async def test_an_active_item_read_from_the_trash_endpoint_is_not_in_it() -> None:
    view = _View(BoxResponse(success=True, data={"id": "7", "type": "file", "item_status": "active"}))
    assert not await in_trash(view, "7", is_folder=False, to_dict=_plain)


def test_a_deleted_folder_is_no_picker_option() -> None:
    assert folder_option({"id": "12", "type": "folder", "name": "Old", "item_status": "deleted"}) is None
    assert folder_option({"id": "12", "type": "folder", "name": "Old", "item_status": "active"}) is not None
