"""Keep an indexing download alive while its connector is still building it (a source that throttles).

The indexer gives up after 120 s without a byte. A build still running after ``HEAD_WAIT_S`` is answered 200 with
spaces (leading whitespace is valid JSON), then the body. Once the headers are sent no status can say the build
failed, and behind the service's http middleware an error in the body iterator ends the response as if complete. So a
failed build sends nothing more and leaves the response open until the indexer's read limit hangs up, which it hands
back as a stalled download.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from http import HTTPStatus
from typing import TYPE_CHECKING

from fastapi import HTTPException
from fastapi.responses import Response, StreamingResponse

from app.connectors.core.base.error.stream_errors import STREAM_PADDED_HEADER
from app.core.org_context import spawn_in_request

if TYPE_CHECKING:
    import logging
    from collections.abc import AsyncIterator, Coroutine

    from fastapi import Request

# Under the indexer's 120 s read limit; an earlier answer or error reaches it unchanged.
HEAD_WAIT_S = 100.0
KEEPALIVE_S = 20.0
# Under the indexer's 30 minute budget for one record.
MAX_BUILD_S = 1200.0
# How long a failed build's response stays open for a client that never hangs up. Above its read limit and its
# record budget, so the client always leaves first.
QUIET_S = 3600.0
# A padded download holds an indexing slot for as long as it runs, so one connector gets few; the rest stall as before.
MAX_PADDED_PER_CONNECTOR = 2

_padded: Counter[str] = Counter()


async def _client_gone(request: Request) -> None:
    # Awaited: behind a BaseHTTPMiddleware ``request.is_disconnected()`` always answers False.
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def pad_while_built(
    request: Request, work: Coroutine[object, object, Response], *, connector_id: str, record_id: str,
    logger: logging.Logger,
) -> Response:
    """``work``'s response, unchanged when it is ready in ``HEAD_WAIT_S``; else a padded one. ``work`` is cancelled
    when the client leaves."""
    task = spawn_in_request(asyncio.wait_for(work, MAX_BUILD_S))
    gone = spawn_in_request(_client_gone(request))
    gone.add_done_callback(lambda left: left.cancelled() or task.cancel())
    task.add_done_callback(lambda built: built.cancelled() or built.exception())
    try:
        both = {task, gone}
        await asyncio.wait(both, timeout=HEAD_WAIT_S, return_when=asyncio.FIRST_COMPLETED)
        if not (task.done() or gone.done()) and _padded[connector_id] >= MAX_PADDED_PER_CONNECTOR:
            await asyncio.wait(both, return_when=asyncio.FIRST_COMPLETED)
        if gone.done() and (not task.done() or task.cancelled()):
            raise HTTPException(status_code=499, detail="Client closed request")
        if task.done():
            gone.cancel()
            return task.result()
    except BaseException:
        task.cancel()
        gone.cancel()
        raise

    _padded[connector_id] += 1

    def release(_: object) -> None:
        _padded[connector_id] -= 1
        if not _padded[connector_id]:
            del _padded[connector_id]

    task.add_done_callback(release)
    return StreamingResponse(
        _padded_body(task, gone, record_id, logger), media_type="application/octet-stream", headers={STREAM_PADDED_HEADER: "1"},
    )


async def _padded_body(
    task: asyncio.Task[Response], gone: asyncio.Task[None], record_id: str, logger: logging.Logger,
) -> AsyncIterator[bytes]:
    try:
        while not (task.done() or gone.done()):
            yield b" "
            await asyncio.wait({task, gone}, timeout=KEEPALIVE_S, return_when=asyncio.FIRST_COMPLETED)
        if gone.done():
            return
        error = TimeoutError() if task.cancelled() else task.exception()
        built = None if error else task.result()
        # The headers already said 200: an answer that is not one (another status, nothing) is a failure too.
        if not isinstance(built, Response) or built.status_code != HTTPStatus.OK:
            logger.warning(
                "The slow download of record %s failed after its headers were sent: %s", record_id,
                type(error).__name__ if error else f"status {getattr(built, 'status_code', None)}",
            )
            # Never ended or raised from here: either would reach the indexer as a complete body.
            await asyncio.wait({gone}, timeout=QUIET_S)
            return
        if isinstance(built, StreamingResponse):
            async for chunk in built.body_iterator:
                yield chunk
        else:
            yield built.body
    finally:
        task.cancel()
        gone.cancel()
