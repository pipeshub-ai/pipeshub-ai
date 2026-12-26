"""The parse worker's synchronous client of ``/table-structure``: it reads every answer as the async client does, and the
worker's wait ends at ``timeout_s`` however slowly the service takes the upload."""
from __future__ import annotations

import time
from typing import TYPE_CHECKING

import httpx
import pytest

from app.modules.parsers.pdf.table_hybrid_client import TableStructureClient
from app.modules.parsers.pdf.table_hybrid_sync_client import SyncTableClient
from app.services.docling.table_structure_schema import ModelInfo, config_hash

if TYPE_CHECKING:
    from collections.abc import Iterator

OK_BODY = {
    "v": 1,
    "tables": [{"id": "a", "status": "ok", "n_rows": 1, "n_cols": 1, "cells": [{"r0": 0, "r1": 1, "c0": 0, "c1": 1, "tokens": [0]}]}],
    "model": ModelInfo(docling_ibm_models="4.0.4", mode="accurate", weights_sha256="w", config_sha256=config_hash("4.0.4", "accurate", "w")).model_dump(),
}
META = {"v": 1, "tables": [{"id": "a"}]}

ANSWERS = [
    httpx.Response(200, json=OK_BODY),
    httpx.Response(429, json={}),
    httpx.Response(429, json={"errorCode": "deadline"}),
    httpx.Response(422, json={"errorCode": "invalid_request"}),
    httpx.Response(404, json={}),
    httpx.Response(405, json={}),
    httpx.Response(409, json={"errorCode": "mode_not_supported"}),
    httpx.Response(409, json={"errorCode": "unsupported_workers"}),
    httpx.Response(401, json={"detail": "Token expired"}),
    httpx.Response(403, json={}),
    httpx.Response(500, json={}),
    httpx.Response(200, json={"nonsense": True}),
    httpx.Response(200, content=b"not json"),
]


def _answer(template: httpx.Response) -> httpx.Response:
    return httpx.Response(template.status_code, headers=template.headers, content=template.content)


@pytest.mark.parametrize("template", ANSWERS, ids=lambda r: f"{r.status_code}-{r.content[:24]!r}")
async def test_both_clients_read_an_answer_the_same_way(template: httpx.Response) -> None:
    async_out = await TableStructureClient("http://svc", httpx.MockTransport(lambda _r: _answer(template))).post_batch(
        META, {"c0": b"png"}, deadline_ms=5000, timeout_s=5.0
    )
    sync_out = SyncTableClient("http://svc", httpx.MockTransport(lambda _r: _answer(template))).post_batch(
        META, {"c0": b"png"}, deadline_ms=5000, timeout_s=5.0
    )
    assert (sync_out.kind, sync_out.status_code) == (async_out.kind, async_out.status_code)


def test_the_service_deadline_429_is_a_deadline_not_a_busy_service() -> None:
    out = SyncTableClient("http://svc", httpx.MockTransport(lambda _r: httpx.Response(429, json={"errorCode": "deadline"}))).post_batch(
        META, {"c0": b"png"}, deadline_ms=5000, timeout_s=5.0
    )
    assert out.kind == "deadline"


class SlowReader(httpx.BaseTransport):
    """A service that takes the upload a little at a time and then answers: each read is quick, the whole is not."""

    def __init__(self, per_chunk_s: float) -> None:
        self.per_chunk_s = per_chunk_s
        self.read_all = False

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        stream: Iterator[bytes] = iter(request.stream)  # type: ignore[arg-type]
        for _chunk in stream:
            time.sleep(self.per_chunk_s)
        self.read_all = True
        return httpx.Response(200, json=OK_BODY)


def test_a_slow_upload_ends_the_wait_at_the_timeout() -> None:
    transport = SlowReader(per_chunk_s=0.05)
    files = {f"c{i}": b"\0" * (256 * 1024) for i in range(8)}  # many body chunks: their reads add up to seconds
    started = time.monotonic()
    out = SyncTableClient("http://svc", transport).post_batch(META, files, deadline_ms=5000, timeout_s=0.5)
    waited = time.monotonic() - started
    assert out.kind == "timeout"
    assert waited < 1.5, waited
