"""A stream's 502 or 504 can say the source itself failed, and the indexer's error keeps that.

Without ``X-Source-Outage`` the same status may come from PipesHub's own storage or a proxy, so nothing is claimed.
"""
from __future__ import annotations

import pytest
from aiohttp import web

from app.utils.api_call import ApiCallError, make_api_call, relay_stored_file
from tests.unit.services.messaging.spool_support import serve  # noqa: F401

# Spelled out: the header is the contract between the connectors service and indexing.
SOURCE_OUTAGE_HEADER = "X-Source-Outage"


@pytest.mark.parametrize("read", ["make_api_call", "relay_stored_file"])
@pytest.mark.parametrize("status", [502, 504])
@pytest.mark.parametrize("marked", [True, False])
async def test_both_reads_keep_the_source_outage(serve, read: str, status: int, marked: bool) -> None:  # noqa: F811
    async def handler(_request: web.Request) -> web.Response:
        headers = {SOURCE_OUTAGE_HEADER: "1"} if marked else {}
        return web.json_response({"detail": "Could not reach GitLab."}, status=status, headers=headers)

    serve.add("/s", handler)
    base = await serve.up()
    with pytest.raises(ApiCallError) as raised:
        if read == "make_api_call":
            await make_api_call.__wrapped__(f"{base}/s", "t")  # one attempt: the retries wait for seconds
        else:
            await relay_stored_file(f"{base}/s", "t", media_type="text/plain")

    assert raised.value.status_code == status
    assert raised.value.source_outage is marked
    assert raised.value.source_reason is None, "an outage is not a refusal"
