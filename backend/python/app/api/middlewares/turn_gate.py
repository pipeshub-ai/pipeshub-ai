"""How many chat turns one query worker runs at once.

A turn makes hundreds of short reads, all on the worker's one event loop and its few database connections. Past the number it can serve,
every turn it runs slows every other until their reads give up waiting and searches come back empty. So a turn over the limit waits here,
in order of arrival and before it has read anything, and one that waited too long is told to try again.

A turn's connection is closed with it. The workers share one listening socket and the gateway keeps using the connections it has, so a worker
that took more of them when they were opened would keep answering more than its share; a new connection goes to a worker with time to take it.
"""
from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING

from fastapi import Request
from fastapi.responses import JSONResponse

from app.api.middlewares.request_log import mark_request_failure
from app.utils.logger import create_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.api.middlewares.request_log import ASGIApp, Message, Receive, Scope

logger = create_logger(__name__)

TURNS_ENV = "QUERY_MAX_TURNS_PER_WORKER"      # 0: no limit
DEFAULT_TURNS = 40
MAX_WAIT_SECONDS = 50.0      # under the 60 s a signed turn header lives (RESOLVED_TURN_TTL_S): a turn let in later would be refused as expired
BUSY = "PipesHub is answering a lot of questions right now. Please try again in a minute."


def turns_per_worker() -> int:
    raw = os.getenv(TURNS_ENV, "").strip()
    if not raw:
        return DEFAULT_TURNS
    if not raw.isdigit():
        # Raising here would restart every worker for ever, with the reason only in the log.
        logger.warning("%s must be a whole number, 0 for no limit, got %r: using %d", TURNS_ENV, raw, DEFAULT_TURNS)
        return DEFAULT_TURNS
    return int(raw)


class TurnGate:
    def __init__(self, app: ASGIApp, limit: int | None = None, max_wait: float = MAX_WAIT_SECONDS) -> None:
        self.app, self.max_wait = app, max_wait
        limit = turns_per_worker() if limit is None else limit
        self._slots = asyncio.Semaphore(limit) if limit else None

    async def __call__(self, scope: Scope, receive: Receive, send: Callable[[Message], Awaitable[None]]) -> None:
        if self._slots is None or scope["type"] != "http" or scope["method"] != "POST" \
                or not scope["path"].rstrip("/").endswith(("/chat", "/chat/stream")):
            await self.app(scope, receive, send)
            return
        try:
            async with asyncio.timeout(self.max_wait):
                await self._slots.acquire()
        except TimeoutError:
            mark_request_failure(Request(scope), error_class="unavailable", reason="turn_gate_full")
            await JSONResponse(status_code=503, content={"detail": BUSY}, headers={"Retry-After": "30"})(scope, receive, send)
            return

        async def send_and_close(message: Message) -> None:
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", ()), (b"connection", b"close")]}
            await send(message)

        try:
            await self.app(scope, receive, send_and_close)
        finally:
            self._slots.release()
