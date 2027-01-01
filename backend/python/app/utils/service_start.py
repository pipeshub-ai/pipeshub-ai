"""Answer HTTP while a service is still starting, and say so.

uvicorn opens the port only once the lifespan's start-up has returned, so a slow start looks like a dead process.
``serve_while_starting`` runs the start-up beside the server instead: ``/health/live`` answers at once, and every other
path answers 503 ``starting`` until the start-up is done. Alive is not ready: only ``/health`` answering 200 means the
service serves.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from starlette.responses import JSONResponse

from app.core.org_context import spawn_detached
from app.utils import error_class

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable
    from contextlib import AbstractAsyncContextManager

    from starlette.types import ASGIApp, Receive, Scope, Send

LIVE_PATH = "/health/live"
# A step longer than this is reported as stalled. A first start after an upgrade may fill in stored fields for minutes.
STALLED_AFTER_S = 900.0


class ServiceStart:
    """How far one process's start-up is."""

    def __init__(self, service: str, *, stalled_after_s: float = STALLED_AFTER_S) -> None:
        super().__init__()
        self.service = service
        self.ready = False
        self.failed = False
        self.step = "process"
        self._stalled_after_s = stalled_after_s
        self._began = self._step_began = time.monotonic()

    def at(self, step: str) -> None:
        """The start-up reached ``step``."""
        self.step, self._step_began = step, time.monotonic()

    @property
    def elapsed_s(self) -> float:
        return time.monotonic() - self._began

    @property
    def stalled(self) -> bool:
        return not self.ready and time.monotonic() - self._step_began > self._stalled_after_s

    def report(self) -> dict[str, Any]:
        status = "start_failed" if self.failed else "start_stalled" if self.stalled else "starting"
        return {"status": status, "step": self.step, "starting_s": round(self.elapsed_s, 1)}

    async def watch(self, logger: logging.Logger) -> None:
        """One ERROR for each step that stalls, until the service is ready."""
        reported: str | None = None
        while not self.ready:
            if self.stalled and reported != self.step:
                reported = self.step
                logger.error(
                    "service.start.stalled", extra={"step": self.step, "starting_s": round(self.elapsed_s)},
                )
            await asyncio.sleep(min(5.0, self._stalled_after_s / 2))


class StartGate:
    """Outermost middleware: nothing but ``LIVE_PATH`` reaches the app before it is ready, since what a route or another
    middleware needs may not exist yet."""

    def __init__(self, app: ASGIApp, start: ServiceStart) -> None:
        super().__init__()
        self._app = app
        self._start = start

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] == LIVE_PATH:
            # A stalled or failed start does not end by itself: only a restart helps, which is what liveness is for.
            down = self._start.failed or self._start.stalled
            content = self._start.report() if down else {"status": "alive"}
            await JSONResponse(content, status_code=503 if down else 200)(scope, receive, send)
            return
        if self._start.ready or scope["type"] == "lifespan":
            await self._app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1013})
            return
        await JSONResponse(self._start.report(), status_code=503, headers={"Retry-After": "5"})(scope, receive, send)


def _stop_process() -> None:
    # As a stop from outside: uvicorn runs the shutdown and exits, and what supervises the process starts it again.
    os.kill(os.getpid(), signal.SIGTERM)


def serve_while_starting(
    lifespan: Callable[[Any], AbstractAsyncContextManager[None]],
    start: ServiceStart,
    logger: logging.Logger,
    *,
    stop_process: Callable[[], None] = _stop_process,
) -> Callable[[Any], AbstractAsyncContextManager[None]]:
    """``lifespan``, entered beside the server instead of before it.

    One task enters and leaves it. A start-up that fails stops the process, as it did when uvicorn waited for it. A stop
    during the start-up cancels it, and ``lifespan`` undoes what it had started.
    """

    @asynccontextmanager
    async def serving(app: Any) -> AsyncGenerator[None, None]:  # noqa: ANN401
        stop = asyncio.Event()

        async def own() -> None:
            try:
                async with lifespan(app):
                    start.ready = True
                    logger.info("service.start.ready", extra={"starting_s": round(start.elapsed_s, 1)})
                    await stop.wait()
            except Exception as exc:
                if start.ready:
                    raise
                start.failed = True
                error_class.log_failure(
                    logger, "service.start.failed", exc, level=logging.ERROR, step=start.step, include_error_text=False,
                )
                stop_process()
                raise

        owner = spawn_detached(own(), name=f"{start.service}-start")
        watch = spawn_detached(start.watch(logger), name=f"{start.service}-start-watch")
        try:
            yield
        finally:
            watch.cancel()
            stop.set()
            cancelled = not start.ready and owner.cancel()
            try:
                await owner
            except asyncio.CancelledError:
                if not cancelled:
                    raise
            finally:
                with contextlib.suppress(asyncio.CancelledError):
                    await watch

    return serving
