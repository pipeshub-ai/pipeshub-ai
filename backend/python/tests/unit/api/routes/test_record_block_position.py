"""The block-position route a shared citation link opens at: the read route's gate, then the
block's page, slide, sheet, row and box as a citation's metadata names them."""

from __future__ import annotations

import asyncio
import contextvars
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.api.routes import records as route
from app.core.org_context import OrgContext, bind
from app.models.blocks import BlockType
from app.modules.demo_data import access as demo_access
from app.utils.chat_helpers import get_enhanced_metadata
from app.utils.error_class import classify_error
from app.utils.fetch_full_record import STORAGE_ERROR, UNAVAILABLE
from tests.support.log_capture import assert_text_free, failure_line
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


def _unavailable(reason: str) -> dict:
    """What the reader answers for a record it produced no content for, as it does (not raised)."""
    return {"ok": False, "not_available_ids": ["r-1"], "unavailable_reasons": {"r-1": reason}}


async def _position(record: dict | None, block_index: int, *, access: bool = True, reason: str = UNAVAILABLE) -> dict:
    request, _, _ = _request(access=access)
    fetched = {"ok": True, "records": [record]} if record else _unavailable(reason)
    with patch.object(route, "_fetch_multiple_records_impl", AsyncMock(return_value=fetched)):
        return await route.get_block_position("r-1", request, block_index)


async def test_a_slide_block_answers_its_slide_page_box_and_text() -> None:
    assert await _position(_deck(), 1) == {
        "recordId": "r-1", "blockIndex": 1, "pageNum": [3], "blockNum": [2], "slideNumber": 3,
        "boundingBox": BOX, "text": "Dose is 5 mg",
    }


async def test_the_record_is_read_in_the_bound_org_not_the_tokens() -> None:
    request, _, _ = _request()
    # The token names another org than the one bound (o-1): the read must take the bound one.
    request.state.user = {**request.state.user, "orgId": "o-token"}
    fetch = AsyncMock(return_value={"ok": True, "records": [_deck()]})
    with patch.object(route, "_fetch_multiple_records_impl", fetch), \
            patch.object(route, "_check_access", AsyncMock(return_value={"r-1"})):
        await route.get_block_position("r-1", request, 0)
    assert fetch.await_args.kwargs["org_id"] == "o-1"
    assert fetch.await_args.kwargs["accessible"] == {"r-1"}


async def test_a_spreadsheet_row_answers_its_sheet_and_row() -> None:
    got = await _position(_workbook(), 0)
    assert (got["sheetName"], got["sheetNum"], got["blockNum"]) == ("Stock", 2, [9])
    assert "pageNum" not in got


async def test_a_spreadsheet_block_without_a_row_names_no_row_or_sheet() -> None:
    """The record page then opens the file at the top, not at sheet 1 row 1."""
    book = _workbook()
    book["block_containers"]["blocks"][0]["data"] = "a sheet's summary"
    got = await _position(book, 0)
    assert got == {"recordId": "r-1", "blockIndex": 0, "text": "a sheet's summary"}


async def test_no_access_is_the_404_a_missing_record_gets_and_nothing_is_read() -> None:
    request, _, _ = _request(access=False)
    fetch = AsyncMock()
    with patch.object(route, "_fetch_multiple_records_impl", fetch), pytest.raises(HTTPException) as err:
        await route.get_block_position("r-1", request, 0)
    assert (err.value.status_code, err.value.detail) == (404, "Record not found")
    fetch.assert_not_awaited()


@pytest.mark.parametrize("record, index", [(None, 0), (_deck(), 2)])
async def test_a_block_the_record_does_not_hold_is_the_same_404_as_a_refusal(record: dict | None, index: int) -> None:
    with pytest.raises(HTTPException) as err:
        await _position(record, index)
    assert (err.value.status_code, err.value.detail) == (404, "Record not found")


async def test_a_store_that_failed_is_a_503_to_retry_not_the_404_of_a_missing_block() -> None:
    """The reader answers a failed graph or blob read with a reason, not an exception: it is still an outage, and the
    same retryable 503 the read route answers."""
    with pytest.raises(HTTPException) as err:
        await _position(None, 0, reason=STORAGE_ERROR)
    assert (err.value.status_code, err.value.headers) == (503, {"Retry-After": "5"})


async def test_a_hidden_demo_record_is_the_same_404_and_nothing_is_read() -> None:
    request, _, _ = _request()
    fetch = AsyncMock()
    with patch.object(demo_access, "is_hidden_demo_record", AsyncMock(return_value=True)), \
            patch.object(route, "_fetch_multiple_records_impl", fetch), pytest.raises(HTTPException) as err:
        await route.get_block_position("r-1", request, 0)
    assert (err.value.status_code, err.value.detail) == (404, "Record not found")
    fetch.assert_not_awaited()


_MIXED = [
    {"index": 0, "type": BlockType.TEXT.value, "data": "Dose is 5 mg", "citation_metadata": {"page_number": 2}},
    {"index": 1, "type": BlockType.IMAGE.value, "data": {"uri": "data:image/png;base64,AAAA"}, "citation_metadata": {"page_number": 3}},
    {"index": 2, "type": BlockType.TABLE_ROW.value,
     "data": {"row_natural_language_text": "Lot 7", "row_number": 4, "sheet_name": "S2", "sheet_number": 2}},
]


@pytest.mark.parametrize(("index", "ext"), [(0, "pdf"), (1, "pdf"), (2, "xlsx")])
async def test_only_position_fields_and_the_text_a_chat_citation_shows(index: int, ext: str) -> None:
    record = {"id": "r-1", "virtual_record_id": "v", "extension": ext, "record_name": "private-name.pdf",
              "weburl": "https://source/private", "mime_type": "application/pdf",
              "block_containers": {"blocks": _MIXED, "block_groups": []}}
    got = await _position(record, index)
    assert set(got) <= {"recordId", "blockIndex", *route._POSITION_FIELDS.values()}
    assert got.get("text", "") == get_enhanced_metadata(record, _MIXED[index], {"extension": ext})["blockText"]


async def test_no_bound_org_is_a_500_not_a_read() -> None:
    request, _, _ = _request()
    fetch = AsyncMock()
    with patch.object(route, "_fetch_multiple_records_impl", fetch), pytest.raises(HTTPException) as err:
        # A fresh context: no org bound, as for a request the middleware never bound.
        await asyncio.get_running_loop().create_task(route.get_block_position("r-1", request, 0), context=contextvars.Context())
    assert err.value.status_code == 500
    fetch.assert_not_awaited()


async def test_a_failed_read_is_a_500_logged_once_without_its_text(caplog: pytest.LogCaptureFixture) -> None:
    request, _, _ = _request()
    logger = logging.getLogger("test.record_block")
    request.app.container.logger = lambda: logger
    boom = RuntimeError("secret block text")
    with caplog.at_level(logging.DEBUG, logger=logger.name), \
            patch.object(route, "_fetch_multiple_records_impl", AsyncMock(side_effect=boom)), \
            pytest.raises(HTTPException) as err:
        await route.get_block_position("r-1", request, 0)
    assert (err.value.status_code, err.value.detail) == (500, "Failed to read the block")
    fields = failure_line(caplog.records, "record_block.read", classify_error(boom), logging.ERROR, "secret block text")
    assert (fields.get("record_id"), fields.get("block_index")) == ("r-1", 0)
    assert_text_free(caplog.records, "secret block text")
