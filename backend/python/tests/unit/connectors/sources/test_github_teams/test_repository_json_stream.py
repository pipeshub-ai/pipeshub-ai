"""A GitHub file fetched from the git cache or the REST API is served as the file's own bytes, and the indexer reads it raw.

The git content source returns bytes, and the stream serves them under the record's mime (``application/json`` for a
`.json`). The indexer's download then must not decode them: a `.json` is indexed as its own lines.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web

from app.connectors.sources.github_teams.streaming import StreamingHelper
from app.models.entities import CodeFileRecord
from app.utils.api_call import make_api_call

BODY = b'{\n  "zeta": 1,\n  "alpha": [\n    1,\n    2\n  ]\n}\n'


@pytest.mark.parametrize("source", ["git_cache", "rest"])
async def test_a_json_file_is_streamed_as_its_bytes_and_read_raw_by_the_indexer(source: str) -> None:
    record = MagicMock(spec=CodeFileRecord)
    record.record_type = "CODE_FILE"
    record.record_name = "a.json"
    record.external_record_id = "ext"
    record.mime_type = "application/json"
    record.id = "rec-1"
    connector = MagicMock()
    connector.data_source = object()
    connector.runtime.refresh_token_if_needed = AsyncMock()
    connector.repos.fetch_code_file_content = AsyncMock(return_value=BODY)  # both sources return bytes
    response = await StreamingHelper(connector)._stream_record(record)
    assert response.media_type == "application/json"

    async def handler(_request: web.Request) -> web.StreamResponse:
        out = web.StreamResponse(headers={"Content-Type": response.media_type})
        await out.prepare(_request)
        async for chunk in response.body_iterator:
            await out.write(chunk)
        await out.write_eof()
        return out

    app = web.Application()
    app.router.add_get("/s", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        raw = await make_api_call(f"http://127.0.0.1:{port}/s", "t", spool_body=True, raw_body=True)
    finally:
        await runner.cleanup()
    assert raw == {"is_json": False, "data": BODY}
