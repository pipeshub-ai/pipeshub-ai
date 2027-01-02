"""A Notion page that takes long to read reaches indexing, and a retry reuses what the sync already read."""
from __future__ import annotations

import asyncio
import contextlib
import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import Response, StreamingResponse

from app.api.middlewares.service_auth import install_service_auth
from app.config.constants.arangodb import Connectors
from app.connectors.api import padded_stream, router
from app.connectors.api.linked_items import _parse
from app.connectors.core.base.error.stream_errors import STREAM_PADDED_HEADER
from app.connectors.sources.notion.connector import NotionConnector
from app.models.blocks import BlocksContainer
from app.models.entities import RecordType
from app.utils import api_call
from app.utils.api_call import ApiCallTimedOut, make_api_call
from tests.unit.connectors.sources.test_notion_row_properties import (
    _EDITED,
    _PAGE_ID,
    _connector,
    _Notion,
    _page,
    _stored,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_ROUTER = "app.connectors.api.router"
_COMMENT = {
    "id": "c1", "discussion_id": "d1", "created_time": _EDITED, "last_edited_time": _EDITED,
    "rich_text": [{"type": "text", "plain_text": "kept note", "text": {"content": "kept note"}}], "attachments": [],
}


def _record(record_type: RecordType = RecordType.WEBPAGE, revision: str = _EDITED) -> object:
    record = _stored(revision, record_type)
    record.org_id, record.connector_name, record.connector_id = "org-1", Connectors.NOTION, "notion-1"
    return record


def _synced(notion: _Notion) -> NotionConnector:
    connector = _connector(notion, per_user=False)
    connector._resolve_child_reference_blocks = AsyncMock()
    connector._sync_comments[_PAGE_ID] = (_EDITED, {})
    return connector


def _slow(connector: object, seconds: float) -> None:
    read = connector._fetch_page_as_blocks

    async def throttled(*args: object, **kwargs: object) -> object:
        await asyncio.sleep(seconds)
        return await read(*args, **kwargs)

    connector._fetch_page_as_blocks = throttled


@contextlib.asynccontextmanager
async def _internal_route(
    monkeypatch: pytest.MonkeyPatch, connector: object, record: object,
) -> AsyncIterator[str]:
    """``stream_record_internal`` itself on a real server, its graph and registry lookups answered here."""
    for name, value in (
        ("get_record_or_503", record), ("get_org_or_503", {"_key": "org-1"}),
        ("get_document_or_503", {"_key": "notion-1"}), ("_get_streaming_connector", connector),
    ):
        monkeypatch.setattr(router, name, AsyncMock(return_value=value))
    monkeypatch.setattr(router, "refuse_connector_state", MagicMock())
    app = FastAPI()
    app.container, app.state.connector_registry = MagicMock(), MagicMock()
    install_service_auth(app, {"/s", "/api/v1/internal/stream/record/r-1", "/api/v1/internal/stream/record/r-1/"})

    @app.get("/s")
    @app.get("/api/v1/internal/stream/record/r-1/")
    async def stream(request: Request, allowPadding: bool = False) -> Response:
        return await router.stream_record_internal(
            request, "r-1", graph_provider=MagicMock(), config_service=AsyncMock(), claims={"orgId": "org-1"},
            allowPadding=allowPadding,
        )

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="critical", lifespan="off"))
    running = asyncio.create_task(server.serve())
    while not server.started:  # noqa: ASYNC110 -- uvicorn offers no event for it
        await asyncio.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}/s"
    finally:
        server.should_exit = True
        server.force_exit = True
        await running


@pytest.mark.parametrize("pages", [1, 2])
async def test_a_slow_page_reaches_the_indexer(monkeypatch, pages: int) -> None:
    monkeypatch.setattr(api_call, "_CALL_SOCK_READ_S", 1.0)
    monkeypatch.setattr(api_call, "_CALL_TOTAL_S", 1.5)
    monkeypatch.setattr(padded_stream, "HEAD_WAIT_S", 0.3)
    monkeypatch.setattr(padded_stream, "KEEPALIVE_S", 0.2)
    connector = _synced(_Notion(_page({})))
    _slow(connector, 2.5)
    async with _internal_route(monkeypatch, connector, _record()) as url:
        got = await asyncio.gather(
            *(make_api_call(f"{url}?allowPadding=true", "t", spool_body=True) for _ in range(pages)))
    for answer in got:
        assert BlocksContainer.model_validate(json.loads(answer["data"]))
        assert _parse(answer["data"])


@pytest.mark.parametrize("case", ["not_asked", "file", "other_connector"])
async def test_only_an_asked_for_blocks_download_is_padded(monkeypatch, case: str) -> None:
    monkeypatch.setattr(padded_stream, "HEAD_WAIT_S", 0.0)

    async def answer(_record: object) -> StreamingResponse:
        await asyncio.sleep(0.2)

        async def body() -> AsyncIterator[bytes]:
            yield b"bytes"

        return StreamingResponse(body(), headers={STREAM_PADDED_HEADER: "1"})

    connector = MagicMock(display_name="X", pads_slow_streams=case != "other_connector", rate_budget=None)
    connector.stream_record = answer
    record = _record(RecordType.FILE if case == "file" else RecordType.WEBPAGE)
    async with _internal_route(monkeypatch, connector, record) as url:
        got = await make_api_call(url if case == "not_asked" else f"{url}?allowPadding=true", "t")
    assert got["data"] == b"bytes"


async def test_an_unpadded_answer_never_says_it_is_padded() -> None:
    connector = MagicMock(display_name="X")
    connector.stream_record = AsyncMock(return_value=Response(b"x", headers={STREAM_PADDED_HEADER: "1"}))
    got = await router._unpadded_connector_stream(connector, _record(), None)
    assert STREAM_PADDED_HEADER not in got.headers


def test_notion_downloads_may_be_padded() -> None:
    assert NotionConnector.pads_slow_streams is True


async def _body(connector: NotionConnector, revision: str = _EDITED) -> bytes:
    response = await connector._stream_record_once(_record(revision=revision))
    return b"".join([chunk async for chunk in response.body_iterator])


@pytest.mark.parametrize("first", ["fails_after_comments", "is_never_delivered"])
async def test_the_syncs_comments_outlive_an_attempt(first: str) -> None:
    notion = _Notion(_page({}))
    connector = _synced(notion)
    connector._sync_comments[_PAGE_ID] = (_EDITED, {_PAGE_ID: [(_COMMENT, _PAGE_ID)]})
    if first == "fails_after_comments":
        connector._resolve_child_reference_blocks.side_effect = [RuntimeError("boom"), None]
        with pytest.raises(Exception, match="."):
            await _body(connector)
    else:
        await connector._stream_record_once(_record())
    assert [b["data"] for b in json.loads(await _body(connector))["blocks"]].count("kept note") == 1
    assert notion.requests["comments"] == 0


async def test_a_delivered_page_gives_its_comment_slot_back() -> None:
    notion = _Notion(_page({}))
    connector = _synced(notion)
    await _body(connector)
    assert connector._sync_comments == {}


async def test_delivery_leaves_the_comments_a_later_sync_read() -> None:
    connector = _synced(_Notion(_page({})))
    response = await connector._stream_record_once(_record())
    connector._sync_comments[_PAGE_ID] = ("a-later-revision", {})
    _ = [chunk async for chunk in response.body_iterator]
    assert connector._sync_comments[_PAGE_ID] == ("a-later-revision", {})


@pytest.mark.parametrize("per_user", [True, False])
async def test_a_reindex_drops_the_syncs_comments(per_user: bool) -> None:
    connector = _synced(_Notion(_page({})))
    connector._load_access_mode = AsyncMock(return_value=per_user)
    connector.data_entities_processor.reindex_existing_records = AsyncMock()
    with contextlib.suppress(Exception):  # only the per-user path is fully wired here
        await connector.reindex_records([_record()])
    assert connector._sync_comments == {}


async def test_a_changed_revision_reads_its_comments_live() -> None:
    notion = _Notion(_page({}))
    await _body(_synced(notion), "another-revision|comments:0123456789abcdef")
    assert notion.requests["comments"] == 1


def _shortened(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_call, "_CALL_SOCK_READ_S", 1.0)
    monkeypatch.setattr(api_call, "_CALL_TOTAL_S", 1.5)
    monkeypatch.setattr(padded_stream, "HEAD_WAIT_S", 0.3)
    monkeypatch.setattr(padded_stream, "KEEPALIVE_S", 0.2)


async def test_a_route_that_takes_the_flag_but_never_pads_loses_a_slow_page(monkeypatch) -> None:
    """The negative control of ``test_a_slow_page_reaches_the_indexer``: without padding the same page stalls."""
    _shortened(monkeypatch)

    async def never_pad(_request: object, work: object, **_kwargs: object) -> object:
        return await work

    monkeypatch.setattr(router, "pad_while_built", never_pad)
    connector = _synced(_Notion(_page({})))
    _slow(connector, 2.5)
    async with _internal_route(monkeypatch, connector, _record()) as url:
        with pytest.raises(ApiCallTimedOut):
            await make_api_call(f"{url}?allowPadding=true", "t", spool_body=True)


async def test_the_indexers_address_without_a_slash_is_still_padded(monkeypatch) -> None:
    _shortened(monkeypatch)
    connector = _synced(_Notion(_page({})))
    _slow(connector, 2.5)
    async with _internal_route(monkeypatch, connector, _record()) as url:
        route = f"{url.removesuffix('/s')}/api/v1/internal/stream/record/r-1?allowPadding=true"
        data = (await make_api_call(route, "t", spool_body=True))["data"]
    assert data.startswith(b" ") and BlocksContainer.model_validate(json.loads(data))


@pytest.mark.parametrize("case", ["not_asked", "file", "other_connector"])
async def test_a_connector_cannot_lift_the_indexers_limit_itself(monkeypatch, case: str) -> None:
    _shortened(monkeypatch)

    async def drip(_record: object) -> StreamingResponse:
        async def body() -> AsyncIterator[bytes]:
            for _ in range(6):
                await asyncio.sleep(0.4)
                yield b" "
            yield b"{}"

        return StreamingResponse(body(), headers={STREAM_PADDED_HEADER: "1"}, media_type="application/octet-stream")

    connector = MagicMock(display_name="X", pads_slow_streams=case != "other_connector", rate_budget=None)
    connector.stream_record = drip
    record = _record(RecordType.FILE if case == "file" else RecordType.WEBPAGE)
    async with _internal_route(monkeypatch, connector, record) as url:
        with pytest.raises(ApiCallTimedOut):
            await make_api_call(url if case == "not_asked" else f"{url}?allowPadding=true", "t", spool_body=True)
