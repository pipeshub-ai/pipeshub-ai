"""A page whose attachments or comments could not be read logs what was actually raised under to_stream_error's text:
Notion's refusal stays a WARNING, a bug of ours is an ERROR that names it."""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.sources.client.notion.notion import NotionResponse
from app.utils.logger import log_record_fields
from tests.support.log_capture import logged_line
from tests.unit.connectors.sources.test_notion_connector_sync_reconcile import (
    _connector_with,
    _page,
    _stored,
)


class _Refused(Exception):
    status_code = 403


def _streamed(cause: Exception) -> HTTPException:
    error = HTTPException(500, "Could not retrieve this item. Please try again.")
    error.__cause__ = cause
    return error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cause", "level", "error_type"),
    [(TypeError("'int' object is not iterable"), logging.ERROR, "TypeError"), (_Refused(), logging.WARNING, "_Refused")],
)
async def test_the_failed_read_is_logged_with_its_cause(caplog, cause: Exception, level: int, error_type: str) -> None:
    conn = _connector_with(MagicMock())
    conn.logger = logging.getLogger("test.notion.page_files")
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=_stored("p1"))
    conn._fetch_page_attachments_and_comments = AsyncMock(side_effect=_streamed(cause))
    caplog.set_level(logging.DEBUG, logger=conn.logger.name)

    assert await conn._records_for_search_object(_page("p1"), "page", recheck_comments=True) == []

    assert [r.getMessage() for r in caplog.records].count("notion.page_files_failed") == 1
    line = logged_line(caplog.records, level, "notion.page_files_failed")
    assert log_record_fields(line)["error_type"] == error_type
    assert "p1" in conn._failed_pages


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "error_class"), [(403, "forbidden"), (503, "unavailable")])
async def test_a_block_listing_notion_refuses_is_a_warning_with_its_status(caplog, status: int, error_class: str) -> None:
    ds = MagicMock()
    ds.retrieve_block_children = AsyncMock(return_value=NotionResponse(success=False, error="refused", status_code=status))
    conn = _connector_with(ds)
    del conn._fetch_page_attachments_and_comments  # the real read, which meets the refusal
    conn.logger = logging.getLogger("test.notion.page_files")
    conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=_stored("p1"))
    caplog.set_level(logging.DEBUG, logger=conn.logger.name)

    assert await conn._records_for_search_object(_page("p1"), "page", recheck_comments=True) == []

    assert [r.getMessage() for r in caplog.records].count("notion.page_files_failed") == 1
    line = logged_line(caplog.records, logging.WARNING, "notion.page_files_failed")
    assert not line.exc_info
    assert log_record_fields(line)["error_class"] == error_class
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
