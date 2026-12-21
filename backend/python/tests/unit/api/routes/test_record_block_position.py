"""The block-position route a shared citation link opens at: the read route's gate, then the
block's page, slide, sheet, row and box as a citation's metadata names them."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.api.routes import records as route
from app.core.org_context import OrgContext, bind
from app.models.blocks import BlockType
from app.modules.demo_data import access as demo_access
from tests.unit.api.routes.test_records_read import _request

if TYPE_CHECKING:
    from collections.abc import Iterator

BOX = [{"x": 0.1, "y": 0.2}, {"x": 0.5, "y": 0.2}, {"x": 0.5, "y": 0.3}, {"x": 0.1, "y": 0.3}]


def _deck() -> dict:
    return {
        "id": "r-1", "virtual_record_id": "v-r-1", "extension": "pptx",
        "mime_type": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "block_containers": {"blocks": [
            {"index": 0, "type": BlockType.TEXT.value, "data": "Intro", "citation_metadata": {"page_number": 1, "slide_number": 1}},
            {"index": 1, "type": BlockType.TEXT.value, "data": "Dose is 5 mg",
             "citation_metadata": {"page_number": 3, "slide_number": 3, "bounding_boxes": BOX}},
        ], "block_groups": []},
    }


def _workbook() -> dict:
    return {
        "id": "r-1", "virtual_record_id": "v-r-1", "extension": "xlsx",
        "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "block_containers": {"blocks": [
            {"index": 0, "type": BlockType.TABLE_ROW.value, "parent_index": 0,
             "data": {"row_natural_language_text": "Lot 7 expires 2027", "row_number": 9, "sheet_name": "Stock", "sheet_number": 2}},
        ], "block_groups": []},
    }


@pytest.fixture(autouse=True)
def _demo_data_visible() -> Iterator[None]:
    org = OrgContext(org_id="o-1", user_id="u-1", kind="user", source="jwt", request_id="t")
    with patch.object(demo_access, "is_hidden_demo_record", AsyncMock(return_value=False)), bind(org):
        yield


async def _position(record: dict | None, block_index: int, *, access: bool = True) -> dict:
    request, _, _ = _request(access=access)
    fetched = {"ok": True, "records": [record]} if record else {"ok": False}
    with patch.object(route, "_fetch_multiple_records_impl", AsyncMock(return_value=fetched)):
        return await route.get_block_position("r-1", request, block_index)


async def test_a_slide_block_answers_its_slide_page_box_and_text() -> None:
    assert await _position(_deck(), 1) == {
        "recordId": "r-1", "blockIndex": 1, "pageNum": [3], "blockNum": [2], "slideNumber": 3,
        "boundingBox": BOX, "text": "Dose is 5 mg",
    }


async def test_the_record_is_read_in_the_bound_org() -> None:
    request, _, _ = _request()
    fetch = AsyncMock(return_value={"ok": True, "records": [_deck()]})
    with patch.object(route, "_fetch_multiple_records_impl", fetch):
        await route.get_block_position("r-1", request, 0)
    assert fetch.await_args.kwargs["org_id"] == "o-1"
    assert fetch.await_args.kwargs["accessible"] == {"r-1"}


async def test_a_spreadsheet_row_answers_its_sheet_and_row() -> None:
    got = await _position(_workbook(), 0)
    assert (got["sheetName"], got["sheetNum"], got["blockNum"]) == ("Stock", 2, [9])
    assert "pageNum" not in got


async def test_no_access_is_the_404_a_missing_record_gets_and_nothing_is_read() -> None:
    request, _, _ = _request(access=False)
    fetch = AsyncMock()
    with patch.object(route, "_fetch_multiple_records_impl", fetch), pytest.raises(HTTPException) as err:
        await route.get_block_position("r-1", request, 0)
    assert (err.value.status_code, err.value.detail) == (404, "Record not found")
    fetch.assert_not_awaited()


@pytest.mark.parametrize("record, index", [(None, 0), (_deck(), 2)])
async def test_a_block_the_record_does_not_hold_is_a_404(record: dict | None, index: int) -> None:
    with pytest.raises(HTTPException) as err:
        await _position(record, index)
    assert (err.value.status_code, err.value.detail) == (404, "Block not found")


async def test_a_failed_read_is_a_500_logged_once_without_its_text() -> None:
    request, _, _ = _request()
    boom = RuntimeError("secret block text")
    log = MagicMock()
    with patch.object(route, "_fetch_multiple_records_impl", AsyncMock(side_effect=boom)), \
            patch.object(route, "log_failure", log), pytest.raises(HTTPException) as err:
        await route.get_block_position("r-1", request, 0)
    assert (err.value.status_code, err.value.detail) == (500, "Failed to read the block")
    log.assert_called_once_with(ANY, "record_block.read", boom, include_error_text=False, record_id="r-1", block_index=0)
