"""Within one parse call, each send opens its own connection, so a re-send is not pinned to the pod that just refused it.

A real local uvicorn answers 429 with ``Retry-After: 0`` and then 200; the server notes the client port of each request.
"""
from __future__ import annotations

import asyncio
import socket
import threading
from typing import Any
from unittest.mock import AsyncMock

import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.services.base_client import BaseServiceClient
from app.services.parsing.client import ParsingClient

OK = {"success": True, "block_container": {"blocks": [], "block_groups": []}, "provider_used": "default", "metadata": {}}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _SignalledServer(uvicorn.Server):
    """A uvicorn server that sets ``ready`` once it listens."""

    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.ready = threading.Event()

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if self.started:
            self.ready.set()


class _Server:
    """Answers the first request of each path with a 429 and every later one with a 200, noting who asked."""

    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []
        self.app = FastAPI()

        async def handle(request: Request) -> JSONResponse:
            await request.body()  # read the upload, or the server closes on a client still writing
            self.seen.append(
                {"path": request.url.path, "port": request.client.port, "connection": request.headers.get("connection")}
            )
            count = sum(1 for s in self.seen if s["path"] == request.url.path)
            if count == 1:
                return JSONResponse(status_code=429, headers={"Retry-After": "0"}, content={"success": False})
            return JSONResponse(OK if request.url.path.endswith("parse") else {"ok": True})

        self.app.add_api_route("/api/v1/parse", handle, methods=["POST"])
        self.app.add_api_route("/other", handle, methods=["GET"])
        self.port = _free_port()
        self.server = _SignalledServer(uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> _Server:
        self.thread.start()
        assert self.server.ready.wait(timeout=15), "the local server did not start"
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


@pytest.mark.asyncio
async def test_a_parse_resend_opens_a_new_connection() -> None:
    with _Server() as server:
        url = f"http://127.0.0.1:{server.port}"
        client = ParsingClient(service_url=url, max_retries=2, retry_delay=0.0)
        client._auth_headers = AsyncMock(return_value={})  # type: ignore[method-assign]
        await client.parse(file_content=b"x", record_name="a.csv", mime_type="text/csv", extension="csv")
        sent = [s for s in server.seen if s["path"] == "/api/v1/parse"]
        assert len(sent) == 2
        assert sent[0]["port"] != sent[1]["port"], "the re-send reused the connection"
        assert [s["connection"] for s in sent] == ["close", "close"]

        # Control: a call that does not ask for it keeps its connection within the call.
        other = BaseServiceClient(service_url=url, service_name="Other", max_retries=2, retry_delay=0.0)
        await other._get_json("/other")
        again = [s for s in server.seen if s["path"] == "/other"]
        assert len(again) == 2 and again[0]["port"] == again[1]["port"]
        await asyncio.sleep(0)
