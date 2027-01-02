"""A connector that says nothing until its answer is whole: which downloads wait past the read limit, and how many.

A connector that pads its own slow answers (``pads_slow_streams``, ``app/connectors/api/padded_stream.py``) keeps its own
limits. Every other one is waited for by the indexer, a few downloads at a time.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

from app.services.messaging.download_stall import DownloadStalledRequeue
from app.services.messaging.kafka.handlers import record as record_module
from app.utils import api_call
from tests.support.eventually import until
from tests.unit.services.messaging.spool_support import serve, spool  # noqa: F401
from tests.unit.services.messaging.test_record_handler_parse_now import (
    Harness,
    _payload,
    _record,
)

READ_LIMIT_S = 0.5


class _Connectors:
    """The connectors service: silent for twice the read limit (or until released), then the whole answer."""

    def __init__(self) -> None:
        self.asked = 0
        self.release: asyncio.Event | None = None

    async def answer(self, _request: web.Request) -> web.Response:
        self.asked += 1
        if self.release is not None:
            await self.release.wait()
        else:
            loop = asyncio.get_running_loop()
            ready = loop.time() + 2 * READ_LIMIT_S
            await until(lambda: loop.time() >= ready)
        return web.Response(body=b"the page", content_type="application/octet-stream")


@pytest.fixture
async def connectors(serve, spool, monkeypatch) -> _Connectors:  # noqa: F811
    monkeypatch.setattr(api_call, "_CALL_SOCK_READ_S", READ_LIMIT_S)
    # Here and not in `_index`: patches of downloads that overlap are not undone in the order they were made.
    monkeypatch.setattr(record_module, "generate_jwt", AsyncMock(return_value="token"))
    service = _Connectors()
    serve.add("/api/v1/internal/stream/record/rec-1", service.answer)
    service.base = await serve.up()
    return service


async def _index(service: _Connectors, connector: str, *, connector_id: str = "conn-1", waiting: bool = False) -> Harness:
    """One delivery through the real handler and the real ``make_api_call``."""
    harness = Harness(_record(connectorId=connector_id, connectorName=connector))
    harness.handler.config_service.get_config = AsyncMock(return_value={"connectors": {"endpoint": service.base}})
    names = {"connectorName": connector, "connectorId": connector_id}
    payload = _payload(**names) if waiting else _payload(parseNow=False, forceReindex=True, **names)
    async for _ in harness.handler.process_event("reindexRecord", payload):
        pass
    return harness


@pytest.mark.parametrize("connector", ["LINEAR", "SLACK", "DRIVE WORKSPACE"])
async def test_a_connector_that_cannot_pad_is_waited_for_past_the_read_limit(connectors, connector: str) -> None:
    harness = await _index(connectors, connector)
    assert len(harness.runs) == 1, "the answer was parsed"
    assert connectors.asked == 1, "from one request"


@pytest.mark.parametrize("connector", ["NOTION", "NOTION PERSONAL"])
async def test_a_connector_that_pads_keeps_its_own_limits(connectors, connector: str) -> None:
    """One it leaves unpadded is past its cap, and is to stall: waiting for it would undo that cap."""
    with pytest.raises(DownloadStalledRequeue):
        await _index(connectors, connector)


async def test_a_waiting_reader_keeps_the_short_limit(connectors) -> None:
    with pytest.raises(Exception, match="timed out") as raised:
        await _index(connectors, "LINEAR", waiting=True)
    assert not isinstance(raised.value, DownloadStalledRequeue)


async def test_one_connector_gets_few_long_waits_and_gives_them_back(connectors) -> None:
    """A source that slows every record down must not hold every indexing place."""
    connectors.release = asyncio.Event()
    downloads = [asyncio.create_task(_index(connectors, "LINEAR")) for _ in range(4)]
    try:
        assert await until(lambda: sum(d.done() for d in downloads) == 2)
        stalled = [d.exception() for d in downloads if d.done()]
        assert all(isinstance(e, DownloadStalledRequeue) for e in stalled), stalled
        # Another connector has places of its own.
        other = asyncio.create_task(_index(connectors, "SLACK", connector_id="conn-2"))
        done, _ = await asyncio.wait({other}, timeout=3 * READ_LIMIT_S)
        assert not done
    finally:
        connectors.release.set()
    assert len((await other).runs) == 1
    ended = await asyncio.gather(*downloads, return_exceptions=True)
    assert sum(isinstance(e, Harness) for e in ended) == 2

    connectors.release = None
    assert len((await _index(connectors, "LINEAR")).runs) == 1, "the places are free again"


def test_the_connectors_that_pad_are_the_ones_the_indexer_does_not_wait_for() -> None:
    from app.config.constants.arangodb import Connectors
    from app.connectors.sources.notion.connector import NotionConnector
    from app.connectors.sources.notion_personal.connector import NotionPersonalConnector
    from app.services.messaging.download_stall import PADDING_CONNECTORS

    assert NotionConnector.pads_slow_streams and NotionPersonalConnector.pads_slow_streams
    assert {Connectors.NOTION.value, Connectors.NOTION_PERSONAL.value} == PADDING_CONNECTORS
    sources = Path(__file__).parents[4] / "app" / "connectors" / "sources"
    declared = {p.relative_to(sources).parts[0] for p in sources.rglob("*.py") if "pads_slow_streams = True" in p.read_text()}
    assert declared == {"notion"}, "a new one goes in PADDING_CONNECTORS too"
