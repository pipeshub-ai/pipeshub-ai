"""The Notion agent toolset against Notion-Version 2025-09-03: errors, data sources, titles, long content."""

import asyncio
import json
import logging
import threading
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.sources.client.notion.notion import NotionResponse
from app.utils.error_class import failure_reason
from app.utils.logger import log_record_fields
from tests.support.log_capture import assert_not_logged, failure_line, logged_line

_TOKEN, _FIRST, _LAST, _EMAIL = "secret_abc123", "Alice", "Moreau", "alice.moreau@example.test"
_SENTINELS = (_TOKEN, _FIRST, _LAST, _EMAIL)
_RAISED = f"token {_TOKEN} filter value {_FIRST} {_LAST} <{_EMAIL}>"


def _ok(body: object) -> MagicMock:
    resp = MagicMock()
    resp.success = True
    resp.status_code = 200
    resp.data = MagicMock()
    resp.data.json.return_value = body
    return resp


def _error(status: int, code: str, message: str) -> NotionResponse:
    data = MagicMock()
    data.json.return_value = {"object": "error", "status": status, "code": code, "message": message}
    return NotionResponse(success=False, data=data, error=f"HTTP {status}: ...", status_code=status)


@pytest.fixture
def tool() -> Iterator[tuple[Any, MagicMock]]:
    from app.agents.actions.notion import notion as actions

    with patch.object(actions, "NotionDataSource") as ds_cls:
        yield actions.Notion(MagicMock()), ds_cls.return_value


def test_no_background_thread_is_started() -> None:
    from app.agents.actions.notion import notion as actions

    with patch.object(actions, "NotionDataSource"), patch.object(threading, "Thread") as thread:
        actions.Notion(MagicMock())
    thread.assert_not_called()


def test_errors_carry_notions_message_and_status(tool: tuple[Any, MagicMock]) -> None:
    t, ds = tool
    ds.retrieve_page = AsyncMock(return_value=_error(404, "object_not_found", "Could not find page with ID: x."))
    ok, raw = asyncio.run(t.get_page("x"))
    assert not ok
    body = json.loads(raw)
    assert body["error"] == "Could not find page with ID: x." and body["error_code"] == "object_not_found"
    assert body["status_code"] == 404


def test_an_error_without_a_notion_error_object_answers_its_status_not_the_body(
    tool: tuple[Any, MagicMock], caplog: pytest.LogCaptureFixture,
) -> None:
    t, ds = tool
    data = MagicMock()
    data.json.side_effect = ValueError("not json")
    ds.retrieve_user = AsyncMock(return_value=NotionResponse(
        success=False, data=data, error=f"HTTP 502: <html>{_RAISED}</html>", status_code=502))
    with caplog.at_level("DEBUG"):
        ok, raw = asyncio.run(t.retrieve_user("u"))
    assert not ok and json.loads(raw) == {"error": "Notion answered HTTP 502", "status_code": 502}
    line = logged_line(caplog.records, logging.ERROR, "notion.tool.api_error")
    assert log_record_fields(line)["status_code"] == 502
    assert_not_logged(caplog.records, *_SENTINELS)


def test_an_error_without_a_status_or_body_answers_a_fixed_reason(tool: tuple[Any, MagicMock]) -> None:
    t, ds = tool
    ds.retrieve_user = AsyncMock(return_value=NotionResponse(success=False, error=_RAISED, code="rate_limited"))
    ok, raw = asyncio.run(t.retrieve_user("u"))
    assert not ok
    assert json.loads(raw) == {"error": "Notion request failed", "status_code": None, "error_code": "rate_limited"}


def test_notions_error_object_is_logged_by_code_and_status_only(
    tool: tuple[Any, MagicMock], caplog: pytest.LogCaptureFixture,
) -> None:
    t, ds = tool
    ds.retrieve_page = AsyncMock(return_value=_error(400, "validation_error", f"body.title should be ≤ 2000, was {_RAISED}"))
    with caplog.at_level("DEBUG"):
        ok, _ = asyncio.run(t.get_page("x"))
    assert not ok
    line = logged_line(caplog.records, logging.ERROR, "notion.tool.api_error")
    assert line.getMessage() == "notion.tool.api_error"
    assert {k: log_record_fields(line)[k] for k in ("code", "status_code")} == {"code": "validation_error", "status_code": 400}
    assert_not_logged(caplog.records, *_SENTINELS)


class _RaisingHttp:
    """The HTTP client under a real NotionDataSource: every request raises, with text that quotes the request."""

    def __init__(self) -> None:
        self.headers: dict[str, str] = {}


    def get_base_url(self) -> str:
        return "https://api.notion.test/v1"

    async def execute(self, request: object) -> object:
        raise RuntimeError(_RAISED)


def test_a_data_source_call_that_raised_answers_its_class_and_logs_no_text(caplog: pytest.LogCaptureFixture) -> None:
    from app.agents.actions.notion import notion as actions

    client = MagicMock()
    client.get_client.return_value.get_client.return_value = _RaisingHttp()
    t = actions.Notion(client)
    with caplog.at_level("DEBUG"):
        ok, raw = asyncio.run(t.get_page("p1"))
    assert not ok
    assert json.loads(raw) == {"error": failure_reason(RuntimeError(_RAISED))}
    assert not any(v.lower() in raw.lower() for v in _SENTINELS)
    fields = failure_line(caplog.records, "notion.tool.failed", "internal", logging.ERROR, *_SENTINELS, handler="_failed")
    assert fields["operation"] == "request"
    assert_not_logged(caplog.records, *_SENTINELS)


def test_create_row_uses_the_data_source_and_its_title_property(tool: tuple[Any, MagicMock]) -> None:
    t, ds = tool
    ds.retrieve_database = AsyncMock(return_value=_ok({"object": "database", "data_sources": [{"id": "ds-1"}]}))
    ds.retrieve_data_source_by_id = AsyncMock(return_value=_ok(
        {"properties": {"Status": {"type": "status"}, "Task": {"type": "title"}}}))
    ds.create_page = AsyncMock(return_value=_ok({"object": "page", "id": "p-1"}))
    ok, _ = asyncio.run(t.create_page("db-1", "Ship it", parent_is_database=True))
    assert ok
    body = ds.create_page.await_args.kwargs["request_body"]
    assert body["parent"] == {"data_source_id": "ds-1"}
    assert body["properties"] == {"Task": {"title": [{"text": {"content": "Ship it"}}]}}


def test_long_content_is_split_across_paragraphs_and_requests(tool: tuple[Any, MagicMock]) -> None:
    t, ds = tool
    ds.create_page = AsyncMock(return_value=_ok({"object": "page", "id": "p-1"}))
    ds.append_block_children = AsyncMock(return_value=_ok({"object": "list", "results": []}))
    content = "\n".join(["x" * 4500] + [f"line {i}" for i in range(150)])
    ok, _ = asyncio.run(t.create_page("parent", "Long", content=content))
    assert ok
    first = ds.create_page.await_args.kwargs["request_body"]["children"]
    assert len(first) == 100
    assert [len(b["paragraph"]["rich_text"][0]["text"]["content"]) for b in first[:3]] == [2000, 2000, 500]
    rest = ds.append_block_children.await_args.kwargs
    assert rest["block_id"] == "p-1" and len(rest["request_body"]["children"]) == 153 - 100


def test_update_page_finds_the_title_property(tool: tuple[Any, MagicMock]) -> None:
    t, ds = tool
    ds.retrieve_page = AsyncMock(return_value=_ok({"properties": {"Name": {"id": "title", "type": "title"}}}))
    ds.update_page_properties = AsyncMock(return_value=_ok({"object": "page"}))
    ok, _ = asyncio.run(t.update_page("p-1", title="Renamed"))
    assert ok
    assert list(ds.update_page_properties.await_args.kwargs["request_body"]["properties"]) == ["Name"]


def test_search_sends_data_source_for_database(tool: tuple[Any, MagicMock]) -> None:
    t, ds = tool
    ds.search = AsyncMock(return_value=_ok({"object": "list", "results": []}))
    asyncio.run(t.search(filter={"property": "object", "value": "database"}))
    assert ds.search.await_args.kwargs["request_body"]["filter"] == {"property": "object", "value": "data_source"}


def test_get_database_includes_the_schema(tool: tuple[Any, MagicMock]) -> None:
    t, ds = tool
    ds.retrieve_database = AsyncMock(return_value=_ok({"object": "database", "data_sources": [{"id": "ds-1"}]}))
    ds.retrieve_data_source_by_id = AsyncMock(return_value=_ok({"properties": {"Name": {"type": "title"}}}))
    ok, raw = asyncio.run(t.get_database("db-1"))
    assert ok and json.loads(raw)["data"]["properties"] == {"Name": {"type": "title"}}


def test_query_tolerates_a_database_get_without_json(tool: tuple[Any, MagicMock]) -> None:
    t, ds = tool
    bad = _ok(None)
    bad.data.json.side_effect = ValueError("not json")
    ds.retrieve_database = AsyncMock(return_value=bad)
    ds.query_data_source_by_id = AsyncMock(return_value=_ok({"object": "list", "results": []}))
    ok, _ = asyncio.run(t.query_database("ds-9"))
    assert ok and ds.query_data_source_by_id.await_args.kwargs["data_source_id"] == "ds-9"


def test_get_page_content_follows_the_cursor(tool: tuple[Any, MagicMock]) -> None:
    t, ds = tool
    para = {"id": "b1", "type": "paragraph", "has_children": False,
            "paragraph": {"rich_text": [{"plain_text": "Hello "}, {"plain_text": "world"}]}}
    child = {"id": "b2", "type": "child_page", "has_children": True, "child_page": {"title": "Sub"}}
    ds.retrieve_block_children = AsyncMock(side_effect=[
        _ok({"results": [para], "has_more": True, "next_cursor": "b2"}),
        _ok({"results": [child], "has_more": False, "next_cursor": None})])
    ok, raw = asyncio.run(t.get_page_content("p-1"))
    assert ok
    blocks = json.loads(raw)["data"]["blocks"]
    assert blocks == [{"id": "b1", "type": "paragraph", "text": "Hello world", "has_children": False},
                      {"id": "b2", "type": "child_page", "text": "Sub", "has_children": True}]
    assert ds.retrieve_block_children.await_args_list[1].kwargs["start_cursor"] == "b2"



_CALLS: list[tuple[str, str, tuple[Any, ...]]] = [
    ("create_page", "create_page", ("parent", "Title")),
    ("get_page", "retrieve_page", ("p1",)),
    ("update_page", "retrieve_page", ("p1", "New title")),
    ("delete_page", "delete_block", ("p1",)),
    ("search", "search", ("q",)),
    ("list_users", "list_users", ()),
    ("retrieve_user", "retrieve_user", ("u1",)),
    ("create_database", "create_database", ("parent", "Title", {})),
    ("query_database", "retrieve_database", ("db1",)),
    ("get_database", "retrieve_database", ("db1",)),
    ("get_page_content", "retrieve_block_children", ("p1",)),
]


@pytest.mark.parametrize(("method", "client_call", "args"), _CALLS)
def test_a_tool_call_that_raises_answers_and_logs_no_exception_text(
    tool: tuple[Any, MagicMock], caplog: pytest.LogCaptureFixture, method: str, client_call: str, args: tuple[Any, ...],
) -> None:
    t, ds = tool
    setattr(ds, client_call, AsyncMock(side_effect=RuntimeError(_RAISED)))
    with caplog.at_level("DEBUG"):
        ok, raw = asyncio.run(getattr(t, method)(*args))
    assert not ok
    assert json.loads(raw) == {"error": failure_reason(RuntimeError(_RAISED))}
    assert not any(v.lower() in raw.lower() for v in _SENTINELS)
    failure_line(caplog.records, "notion.tool.failed", "internal", logging.ERROR, *_SENTINELS, handler="_failed")
    assert_not_logged(caplog.records, *_SENTINELS)


class _Unreadable:
    """A response whose body raises when it is read."""

    success = True
    status_code = 200

    @property
    def data(self) -> object:
        raise RuntimeError(_RAISED)


def test_a_response_that_cannot_be_read_answers_no_exception_text(
    tool: tuple[Any, MagicMock], caplog: pytest.LogCaptureFixture,
) -> None:
    t, ds = tool
    ds.retrieve_user = AsyncMock(return_value=_Unreadable())
    with caplog.at_level("DEBUG"):
        ok, raw = asyncio.run(t.retrieve_user("u1"))
    assert not ok and json.loads(raw) == {"error": failure_reason(RuntimeError(_RAISED))}
    fields = failure_line(caplog.records, "notion.tool.failed", "internal", logging.ERROR, *_SENTINELS, handler="_failed")
    assert fields["operation"] == "handling_response"
    assert_not_logged(caplog.records, *_SENTINELS)
